#!/usr/bin/env bash
# start.sh / stop.sh / status.sh が共有する定数とヘルパ。
# これは source 専用（直接実行しない）。set -e 等は呼び出し側で設定する。

# リポジトリルート（このファイルの1つ上）。呼び出し側が cd 済みでも安全なように絶対解決する。
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

# 閉域キット導入環境向け（M4・scripts/offline/install_offline_kit.sh が tools/node/ へ Node.js を展開する）:
# tools/node/bin が存在すれば PATH の先頭へ足す。marp CLI は node スクリプト（#!/usr/bin/env node）
# のため、絶対パスで起動しても実行時に node が PATH 上で解決できる必要がある。start.sh 経由で
# 起動したアプリ（uvicorn）プロセスはこの PATH を継承する。通常環境では tools/node が無いので no-op。
if [ -d "$ROOT/tools/node/bin" ]; then
  case ":$PATH:" in
    *":$ROOT/tools/node/bin:"*) : ;;  # 既に PATH にあれば重複追加しない
    *) PATH="$ROOT/tools/node/bin:$PATH" ;;
  esac
  export PATH
fi
# 固定版の Codex CLI（tools/codex/・公式の package 一式）。sherpa は `shutil.which("codex")` で探すため、
# PATH に載せるだけで見つかる。付属物（rg・Linux はサンドボックスの bwrap）がそろった一式のときだけ載せる
# ——本体だけの配置を先頭に置くと、付属物のある既存の codex（npm 版等）を覆い隠してシェルが動かない。
sherpa_codex_local_complete() {
  [ -x "$ROOT/tools/codex/bin/codex" ] && [ -x "$ROOT/tools/codex/bin/codex-code-mode-host" ] || return 1
  [ -x "$ROOT/tools/codex/codex-path/rg" ] && [ -x "$ROOT/tools/codex/bin/codex-exec-server" ] || return 1
  if [ "$(uname -s)" = "Linux" ]; then
    [ -x "$ROOT/tools/codex/codex-resources/bwrap" ] || return 1
  fi
  return 0
}
if sherpa_codex_local_complete; then
  case ":$PATH:" in
    *":$ROOT/tools/codex/bin:"*) : ;;
    *) PATH="$ROOT/tools/codex/bin:$PATH" ;;
  esac
  export PATH
fi


# ---------------------------------------------------------------------------
# .env の読み方は**ここに一本化**する（2026-08-17）。以前は 6 通り（丸ごと source ×3・source＋2変数だけ
# 退避 ×1・「未設定なら .env から」ヘルパのコピー ×3）に割れ、優先順位もファイル指定の扱いも
# スクリプトごとに違っていた。実害: `.env` の SHERPA_PORT が既定 8000 で上書きされる／
# `SHERPA_DERIVED_DIR=… make nuke` の明示指定が .env に黙って負ける、など。
#
# 契約（全スクリプト共通）: **呼び出し側の明示指定 ＞ .env ＞ 既定**。ファイルは `SHERPA_ENV_FILE`（無ければ
# リポジトリ直下の .env）。
#   sherpa_dotenv_file            → 読むファイルのパス
#   sherpa_env_default VAR...     → 列挙した変数だけを「未設定のときに限り」.env から取り込む（少数の変数で足りる
#                                   スクリプト向け: start/stop/status/nuke/ocr-up）
#   sherpa_source_dotenv [file]   → .env を丸ごと取り込むが、**呼び出し前から環境にあった変数は上書きしない**
#                                   （アプリ本体のように全変数が要るスクリプト向け: run-api/bootstrap/demo）
# ---------------------------------------------------------------------------
sherpa_dotenv_file() { printf '%s\n' "${SHERPA_ENV_FILE:-$ROOT/.env}"; }

sherpa_env_default() {  # VAR...  （既に環境にあれば何もしない）
  local name file line value
  file="$(sherpa_dotenv_file)"
  [ -f "$file" ] || return 0
  for name in "$@"; do
    [ -n "${!name:-}" ] && continue
    line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${name}=" "$file" | tail -1 || true)"
    [ -n "$line" ] || continue
    value="${line#*=}"
    case "$value" in [[:space:]]*\#*) [ -z "$(printf '%s' "${value%%#*}" | tr -d '[:space:]')" ] && value="" ;; esac   # 「= # …」は空の値
    value="${value#"${value%%[![:space:]]*}"}"      # 「=」の後ろの空白を外す
    case "$value" in   # compose と同じく、引用符の無い値は「空白＋#」から後、引用符の値は閉じた後ろの空白とコメントを外す
      \"*) value="$(printf '%s' "$value" | sed -E 's/^("[^"]*")[[:space:]]*(#.*)?$/\1/')" ;;
      \'*) value="$(printf '%s' "$value" | sed -E "s/^('[^']*')[[:space:]]*(#.*)?\$/\\1/")" ;;
      *) value="$(printf '%s' "$value" | sed -E 's/[[:space:]]+#.*$//; s/[[:space:]]+$//')" ;;
    esac
    value="${value%\"}"; value="${value#\"}"      # 前後の引用符だけ外す
    value="${value%\'}"; value="${value#\'}"
    printf -v "$name" '%s' "$value"
    export "${name?}"
  done
}

sherpa_source_dotenv() {  # [file]
  local file="${1:-$(sherpa_dotenv_file)}" name keys pre_names=() pre_vals=()
  [ -f "$file" ] || return 0
  # .env に書かれているキーのうち、既に環境にあるものを退避 → source → 戻す（明示指定が勝つ）。
  keys="$(grep -oE '^[[:space:]]*(export[[:space:]]+)?[A-Za-z_][A-Za-z0-9_]*=' "$file" | sed -E 's/^[[:space:]]*(export[[:space:]]+)?//; s/=$//' | sort -u || true)"
  for name in $keys; do
    if [ -n "${!name+x}" ]; then pre_names+=("$name"); pre_vals+=("${!name}"); fi
  done
  set -a
  # shellcheck disable=SC1090
  . "$file"
  set +a
  local i
  for i in "${!pre_names[@]}"; do
    printf -v "${pre_names[$i]}" '%s' "${pre_vals[$i]}"
    export "${pre_names[$i]?}"
  done
}

# 起動と同じ読み方（sherpa_source_dotenv・変数の展開を含む）で決まる、変数 $1 の実効の値を出す。
# 呼び出し前から環境にある値が勝つ。読み込みが失敗するか、未定義の変数を参照していれば非 0 を返す。
sherpa_effective_env() {  # $1=変数名
  local file
  file="$(sherpa_dotenv_file)"
  # 書き出された環境と ROOT だけを引き継ぐ別の bash で読む（起動時と同じ環境にそろえる）
  ROOT="$ROOT" bash -c "$(declare -f sherpa_source_dotenv)"'
    set -u
    if [ -f "$1" ]; then sherpa_source_dotenv "$1" >/dev/null 2>&1 || exit 1; fi
    printf "%s" "${!2-}"' _ "$file" "$1"
}

# ランタイム状態（pid/log）の置き場は RUN_DIR の 1 か所（既定 <Sherpa のフォルダ>/data/run）。アプリ（Python）の各部分のログも
# 同じ場所へ書く。相対パスは Sherpa のフォルダ基準（起動したフォルダに依らない・sherpa/log_setup.py::run_dir と同じ解釈）。
# data/ は .gitignore 済み＝配布物にも入らない。テストは APP_PID_FILE / APP_PROC_NEEDLE を環境で差し替えられる。
sherpa_env_default RUN_DIR
RUN_DIR="${RUN_DIR:-$ROOT/data/run}"
case "$RUN_DIR" in
  /*) ;;
  *) RUN_DIR="$ROOT/${RUN_DIR#./}" ;;
esac
export RUN_DIR
APP_PID_FILE="${APP_PID_FILE:-$RUN_DIR/api.pid}"
APP_LOG="$RUN_DIR/api.log"
CADDY_PID_FILE="$RUN_DIR/caddy.pid"
CADDY_LOG="$RUN_DIR/caddy.log"
# 取り込みワーカー（scripts/run-ingest-worker.sh の見張りが pid ファイルの pid）。処理状況ファイルはワーカー本体（Python）が書く。
WORKER_PID_FILE="${WORKER_PID_FILE:-$RUN_DIR/ingest-worker.pid}"
WORKER_LOG="$RUN_DIR/ingest-worker.log"
WORKER_STATE_FILE="${SHERPA_INGEST_STATE_FILE:-$RUN_DIR/ingest_worker_active}"
# 道具のサーバー（HTTP の窓口・scripts/run-mcp.sh が python -m sherpa.mcp_http を exec する）。
MCP_PID_FILE="${MCP_PID_FILE:-$RUN_DIR/mcp.pid}"
MCP_LOG="$RUN_DIR/mcp.log"
# 回答のワーカー（チャットの回答を実行する・scripts/run-answer-worker.sh が python -m sherpa.answer_worker を exec する）。
ANSWER_PID_FILE="${ANSWER_PID_FILE:-$RUN_DIR/answer-worker.pid}"
ANSWER_LOG="$RUN_DIR/answer-worker.log"

# 廃止した SHERPA_LOG_DIR が環境にあるときは黙って無視せず知らせる（ログは RUN_DIR に書く）。
sherpa_warn_legacy_log_dir() {
  [ -n "${SHERPA_LOG_DIR:-}" ] || return 0
  echo "SHERPA_LOG_DIR はもう使いません。ログは ${RUN_DIR} に書きます" >&2
}

# 使う箱（compose のプロジェクト）の名前を SHERPA_PROJECT に入れる。名前は compose と同じ順
# （シェルの COMPOSE_PROJECT_NAME → 設定ファイル → docker-compose.yml の name:）で決める。
# SHERPA_COMPOSE_PROJECT は書かれていれば同じであることを確かめるだけ。食い違えば案内を出して 2 を返す。
# 明示した SHERPA_ENV_FILE が無いか読めなければ、名前を決められないので 3 を返す。
sherpa_project() {
  SHERPA_PROJECT=""
  if [ -n "${SHERPA_ENV_FILE:-}" ] && { [ ! -f "$SHERPA_ENV_FILE" ] || [ ! -r "$SHERPA_ENV_FILE" ]; }; then
    echo "指定された SHERPA_ENV_FILE が無いか読めません: ${SHERPA_ENV_FILE}（箱の名前を決められません）" >&2
    return 3
  fi
  sherpa_env_default COMPOSE_PROJECT_NAME SHERPA_COMPOSE_PROJECT
  SHERPA_PROJECT="${COMPOSE_PROJECT_NAME:-$(sed -n 's/^name:[[:space:]]*//p' "$ROOT/docker-compose.yml" 2>/dev/null | head -n 1)}"
  if [ -n "${SHERPA_COMPOSE_PROJECT:-}" ] && [ "$SHERPA_COMPOSE_PROJECT" != "$SHERPA_PROJECT" ]; then
    echo "箱の名前が食い違っています: 起動に使う名前=${SHERPA_PROJECT} ／ SHERPA_COMPOSE_PROJECT=${SHERPA_COMPOSE_PROJECT}" >&2
    echo "  今までの環境を使い続けるなら、SHERPA_COMPOSE_PROJECT を ${SHERPA_PROJECT} に直してください（データはこの名前の箱にあります）。" >&2
    echo "  新しい環境を作るなら、COMPOSE_PROJECT_NAME と SHERPA_COMPOSE_PROJECT の両方を新しい名前にしてください。" >&2
    echo "  設定ファイル: $(sherpa_dotenv_file)" >&2
    return 2
  fi
  return 0
}

# compose の引数が、箱を作る・起こす・消す操作なら 0。
sherpa_compose_writes() {
  local a
  for a in "$@"; do
    case "$a" in up|start|restart|create|run|rm|-v|--volumes) return 0 ;; esac
  done
  return 1
}

# compose の引数が、箱を作る・起こす操作なら 0。
sherpa_compose_starts() {
  local a
  for a in "$@"; do
    case "$a" in up|start|restart|create|run) return 0 ;; esac
  done
  return 1
}

# docker compose の呼び出しは**必ずこれ経由**（2026-08-18）。compose 自身は「自分のディレクトリの .env」しか
# 読まないため、本番の `SHERPA_ENV_FILE=/etc/sherpa/sherpa.env` に書いた PGPORT/SHERPA_ES_PORT/POSTGRES_PASSWORD 等が
# 無視され、ストアが既定ポート・既定パスワードで上がる事故があった。読む .env は上と同じ 1 か所
# （sherpa_dotenv_file）に揃える。ファイルが無ければ素の docker compose（compose の既定挙動＝リポジトリ直下の .env）。
# 注意: `--env-file` はサブコマンド（up/down/…）より**前**に置く。interpolation はシェル環境変数が --env-file より
# 優先されるので「呼び出し側の明示指定 ＞ .env ＞ 既定」の契約は compose 側でも同じ。
sherpa_compose() {
  local file
  file="$(sherpa_dotenv_file)"
  if [ -n "${SHERPA_ENV_FILE:-}" ] && [ ! -f "$file" ]; then
    echo "指定された SHERPA_ENV_FILE がありません: $file" >&2
    return 2
  fi
  if ! sherpa_project; then
    if sherpa_compose_writes "$@"; then echo "✗ 何も変更せずに止めました。" >&2; return 2; fi
    echo "ⓘ  起動に使う名前（${SHERPA_PROJECT}）の箱を対象に続けます。" >&2
  fi
  if sherpa_compose_starts "$@"; then
    # shellcheck source=scripts/lib/restore_state.sh
    . "$ROOT/scripts/lib/restore_state.sh"
    if [ -e "$(restore_marker_file "$SHERPA_PROJECT")" ]; then
      restore_guard || true
      echo "✗ 何も変更せずに止めました。" >&2
      return 2
    fi
  fi
  # ES・Neo4j・OCR のメモリ上限を全体のメモリから決めて compose に渡す（scripts/lib/mem_budget.sh・割り振り済みなら何もしない）。
  # shellcheck source=scripts/lib/mem_budget.sh
  . "$ROOT/scripts/lib/mem_budget.sh"
  mem_budget_load_env
  mem_budget_apply
  if [ -f "$file" ]; then
    docker compose --env-file "$file" "$@"
  else
    docker compose "$@"
  fi
}

# ---------------------------------------------------------------------------
# macOS（BSD 系コマンド・stock には sha256sum が無い・bash 3.2）向けの互換ヘルパ。
# backup.sh / restore.sh が使う。realpath -m 相当と sha256 計算は GNU coreutils 依存が強く、
# 素の呼び出しだと BSD 環境で即失敗する（check-production.sh の `_resolve_real_path` と同方式）。
# ---------------------------------------------------------------------------

# realpath -m 相当（存在しないパスも正規化できる）。BSD realpath には -m が無く、古い macOS
# （12.3 未満）には realpath 自体が無いため、まず GNU 版を試し、使えなければ python3 の
# os.path.realpath（存在しないパスも扱える）へフォールバックする。両方失敗したら非0・出力なし
# （fail-closed。未解決の文字列へ黙って逃げて誤判定を招かない）。
sherpa_resolve_real_path() {  # $1=path -> stdout に canonical path
  local p="$1"
  if command -v realpath >/dev/null 2>&1; then
    realpath -m -- "$p" 2>/dev/null && return 0
  fi
  "${PYTHON_BIN:-python3}" -c 'import os, sys
print(os.path.realpath(sys.argv[1]))' "$p" 2>/dev/null
}

# $1 が $2 と同じ場所か、その中なら 0。引数は sherpa_resolve_real_path で解いた絶対パス。
# 文字で比べ、実在する所は同じ実体か（-ef＝同じ装置と inode）でも比べる（大文字小文字を区別しないディスク・bind mount）。
sherpa_path_within() {  # $1=中のパス $2=外のパス
  local p="$1" outer="$2" up
  [ "$p" = "$outer" ] && return 0
  case "$p" in "${outer%/}"/*) return 0 ;; esac
  [ -e "$outer" ] || return 1
  while [ -n "$p" ]; do
    if [ -e "$p" ] && [ "$p" -ef "$outer" ]; then return 0; fi
    up="$(dirname "$p")"
    [ "$up" != "$p" ] || return 1
    p="$up"
  done
  return 1
}

# 2 つの置き場が同じ実体か、片方がもう片方の中にあれば 0。
sherpa_paths_overlap() { sherpa_path_within "$1" "$2" || sherpa_path_within "$2" "$1"; }

# sha256 の計算はこれに一本化する（$@ =対象ファイル1件以上）。出力は sha256sum 互換の
# "<hex>  <path>"（path は引数をそのまま反映）。解決順: sha256sum → shasum -a 256（stock macOS）→
# python3。この形式で揃えることで、Linux で取ったバックアップの MANIFEST を macOS で照合でき、
# 逆も成り立つ。
sherpa_sha256_files() {  # file...
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -- "$@"
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 -- "$@"
  else
    "${PYTHON_BIN:-python3}" -c '
import hashlib, sys
for path in sys.argv[1:]:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    print("%s  %s" % (h.hexdigest(), path))
' "$@"
  fi
}

# 1ファイルの hex だけを返す（sha256sum の照合側・restore.sh 向け）。
sherpa_sha256_hex() {  # file
  sherpa_sha256_files "$1" | awk '{print $1}'
}

sherpa_env_default SHERPA_PORT SHERPA_HOST

# ---------------------------------------------------------------------------
# Codex CLI の API キー認証を保証する（2026-08-18）。
# `codex login --with-api-key` は ~/.codex/auth.json（{"auth_mode":"apikey",…}・0600）を書くだけで
# **通信しない**（実測: ネットワーク名前空間を切っても Successfully logged in）。冪等なので毎起動で呼んでよい。
# 方針: .env の OPENAI_API_KEY が実値なら認証する／同じキーで認証済みなら何もしない／
#       サブスク（chatgpt）で認証済みなら**上書きしない**（利用者が選んだ方式を尊重）。
# 戻り値: 0=認証済み（今回実施 or 既に済み）／1=未実施（codex 無し・キー未設定・失敗＝非致命）
# ---------------------------------------------------------------------------
sherpa_codex_ensure_auth() {
  command -v codex >/dev/null 2>&1 || return 1
  sherpa_env_default OPENAI_API_KEY
  local key="${OPENAI_API_KEY:-}" home auth
  case "$key" in ""|sk-REPLACE_ME|REPLACE_ME) return 1 ;; esac
  home="${CODEX_HOME:-$HOME/.codex}"; auth="$home/auth.json"
  if [ -f "$auth" ]; then
    if grep -q '"auth_mode"[[:space:]]*:[[:space:]]*"apikey"' "$auth" 2>/dev/null; then
      grep -qF "\"$key\"" "$auth" 2>/dev/null && return 0        # 同じキーで認証済み
    elif grep -q '"auth_mode"' "$auth" 2>/dev/null; then
      return 0                                                   # 別方式（サブスク等）＝触らない
    fi
  fi
  mkdir -p "$home" && chmod 700 "$home"
  if printf '%s\n' "$key" | codex login --with-api-key >/dev/null 2>&1; then
    echo "Codex CLI を API キーで認証しました（${auth}・通信なし）"
    return 0
  fi
  echo "ⓘ Codex CLI の API キー認証に失敗しました。手動: printenv OPENAI_API_KEY | codex login --with-api-key" >&2
  return 1
}

# アプリの bind/port（run-api.sh と同じ既定）。healthz は常に loopback で確認する
# （0.0.0.0 で待受していても 127.0.0.1 で到達できる）。
SHERPA_PORT="${SHERPA_PORT:-8000}"
HEALTH_URL="http://127.0.0.1:${SHERPA_PORT}/healthz"
CHAT_URL="http://127.0.0.1:${SHERPA_PORT}/ui/chat.html"

# pid ファイルの所有プロセスを見分けるための部分文字列（コマンドラインに含まれる語）。
APP_PROC_NEEDLE="${APP_PROC_NEEDLE:-uvicorn}"
CADDY_PROC_NEEDLE="caddy"
WORKER_PROC_NEEDLE="${WORKER_PROC_NEEDLE:-run-ingest-worker}"
MCP_PROC_NEEDLE="${MCP_PROC_NEEDLE:-sherpa.mcp_http}"
ANSWER_PROC_NEEDLE="${ANSWER_PROC_NEEDLE:-sherpa.answer_worker}"

# pid ファイルから生存している PID を stdout に返す（0）。無い/空/死亡なら非0で何も出さない。
# 注意: これだけでは「pid は生きているが再利用された別プロセス」を見分けられない。
# kill 対象を決める場合や「これは我々の起動したプロセスか」を確認する場合は
# live_matching_pid() を使うこと（RV High-1: pid 再利用対策）。
# 使い方（set -e 下でも安全なように if の条件で使う）:
#   if pid="$(live_pid "$PIDFILE")"; then echo "生存: $pid"; fi
live_pid() {
  local pf="$1" pid
  [ -f "$pf" ] || return 1
  pid="$(cat "$pf" 2>/dev/null || true)"
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  printf '%s' "$pid"
}

# PID のコマンドラインに needle（部分文字列）が含まれるか。
# /proc/$pid/cmdline（NUL 区切り→空白に変換）を優先し、無ければ `ps -o command=` にフォールバック
# （/proc が無い環境・busybox ps 等を想定）。
pid_matches() {
  local pid="$1" needle="$2" cmd=""
  if [ -r "/proc/$pid/cmdline" ]; then
    cmd="$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)"
  fi
  if [ -z "$cmd" ]; then
    cmd="$(ps -o command= -p "$pid" 2>/dev/null || true)"
  fi
  [ -z "$cmd" ] && return 1
  case "$cmd" in
    *"$needle"*) return 0 ;;
    *) return 1 ;;
  esac
}

# pid ファイルが指す PID が「生存」かつ「needle にマッチ（我々が起動したプロセス）」の場合だけ
# PID を stdout に返して 0。判定結果ごとに終了コードを分ける（呼び出し側が挙動を変えられるように）:
#   0: 生存＋一致（正当な PID）
#   1: 未起動／pid ファイル無し／死亡（通常の「起動していない」）
#   2: 生存だが不一致（＝pid 再利用の疑い。プロセスには触らず pid ファイルだけ掃除すべき）
# 使い方:
#   if pid="$(live_matching_pid "$PIDFILE" "$NEEDLE")"; then ... 生存 ...
#   else rc=$?; [ "$rc" = 2 ] && echo "pid 再利用の疑い"; fi
live_matching_pid() {
  local pf="$1" needle="$2" pid
  pid="$(live_pid "$pf")" || return 1
  if pid_matches "$pid" "$needle"; then
    printf '%s' "$pid"
    return 0
  fi
  return 2
}

# 道具のサーバーの 127.0.0.1 のポートにいるものを window（窓口）・other（別のもの）・down（応答なし）で出す（curl 前提・プロキシを通さない）。
# 窓口とみなすのは sherpa/mcp_http/endpoint.py::probe と同じ: 鍵なしの GET /mcp が 401 で WWW-Authenticate が Bearer、鍵なしの POST /close が 401 で invalid_key。
mcp_window_state() {
  local port url t hdr code body
  sherpa_env_default SHERPA_MCP_HTTP_PORT
  port="${SHERPA_MCP_HTTP_PORT:-8765}"
  url="http://127.0.0.1:${port}"
  t="${SHERPA_HEALTH_CURL_TIMEOUT:-3}"
  command -v curl >/dev/null 2>&1 || { echo down; return 0; }
  hdr="$(curl -s -o /dev/null -D - --noproxy '*' --max-time "$t" "$url/mcp" 2>/dev/null | tr -d '\r' || true)"
  if [ -z "$hdr" ]; then echo down; return 0; fi
  code="$(printf '%s\n' "$hdr" | awk 'NR==1 {print $2}')"
  if [ "$code" != 401 ] || ! printf '%s\n' "$hdr" | grep -qiE '^www-authenticate:[[:space:]]*bearer'; then
    echo other; return 0
  fi
  body="$(curl -s -X POST --noproxy '*' --max-time "$t" -w '\n%{http_code}' "$url/close" 2>/dev/null || true)"
  if [ "$(printf '%s\n' "$body" | tail -n 1)" = 401 ] && printf '%s' "$body" | grep -q '"invalid_key"'; then
    echo window
  else
    echo other
  fi
}

# 道具のサーバー（窓口）が応答するか。
mcp_window_ok() {
  [ "$(mcp_window_state)" = window ]
}

# healthz が 200 を返すか（curl 前提・curl が無ければ常に false）。
healthz_ok() {
  command -v curl >/dev/null 2>&1 || return 1
  curl -fsS --max-time "${SHERPA_HEALTH_CURL_TIMEOUT:-3}" "$HEALTH_URL" >/dev/null 2>&1
}

# ---------------------------------------------------------------------------
# 起動時ログローテーション（LOG-2・2026-09-03）: 起動のたびに run/caddy ログを空へ切り詰める
# （旧 `: > "$LOG"`）と、前回の障害調査ができない。既存ログが非空ならタイムスタンプ付きへ退避して
# から空で作り直し、同ファミリー（退避ファイル）の保持数（既定10）超過分だけ
# 古い順に削除する。命名規約は `<stem>-YYYYmmdd-HHMMSS[-N]<拡張子>`——Python 側
# （`sherpa/log_setup.py::rotate_and_prune`・サブシステム専用ログの退避）と揃えている。
# ---------------------------------------------------------------------------

sherpa_log_dir_safe() {
  local path="$1"
  while [ -n "$path" ] && [ "$path" != / ]; do
    [ ! -L "$path" ] && [ "${path##*/}" != .. ] || return 1
    case "$path" in
      */*) path="${path%/*}" ;;
      *) break ;;
    esac
  done
}

sherpa_single_log() {
  [ ! -L "$1" ] && [ -f "$1" ] || return 1
  if [[ "$OSTYPE" = darwin* ]]; then
    [ "$(stat -f %l "$1")" = 1 ]
  else
    [ "$(stat -c %h "$1")" = 1 ]
  fi
}

# $1=ログファイル、$2=保持数（省略時 10）。呼び出し側が事前に mkdir -p している前提（start.sh は RUN_DIR を作成済み）。
sherpa_rotate_log() {
  local log="$1" dir base stem suffix ts archived n
  dir="$(dirname "$log")"
  [ ! -L "$log" ] && sherpa_log_dir_safe "$dir" || return 1
  if [ -e "$log" ]; then sherpa_single_log "$log" || return 1; fi
  mkdir -p "$dir"
  if [ -s "$log" ]; then
    base="$(basename "$log")"
    case "$base" in
      *.*) suffix=".${base##*.}"; stem="${base%.*}" ;;
      *) suffix=""; stem="$base" ;;
    esac
    ts="$(date +%Y%m%d-%H%M%S)"
    archived="$dir/${stem}-${ts}${suffix}"
    n=2
    while [ -e "$archived" ] || [ -L "$archived" ]; do
      archived="$dir/${stem}-${ts}-${n}${suffix}"
      n=$((n + 1))
    done
    mv "$log" "$archived"
  fi
  : > "$log"
  sherpa_prune_log_family "$log" "${2:-10}"
  sherpa_prune_run_dir_total "$dir"
}

# $1=ログのフォルダ、$2=上限バイト（省略時 2GiB・sherpa/log_setup.py の _TOTAL_MAX_BYTES と揃える）。
# 監査・利用実績を除くフォルダ直下の *.log の合計が上限を超えていたら、退避済み（<名前>-YYYYmmdd-HHMMSS[-N].log）を古い順に消す。
# 今書いているログとログ以外のファイルは消さない。
sherpa_prune_run_dir_total() {
  local dir="$1" limit="${2:-2147483648}" total=0 f sz line
  sherpa_log_dir_safe "$dir" || return 0
  for f in "$dir"/*.log; do
    case "${f##*/}" in usage-*|usage.*|audit-*|audit.*) continue ;; esac
    sherpa_single_log "$f" || continue
    sz="$(wc -c < "$f" | tr -d ' ')"
    total=$(( total + sz ))
  done
  [ "$total" -gt "$limit" ] || return 0
  while IFS= read -r line; do
    [ "$total" -gt "$limit" ] || break
    f="$dir/${line#* }"
    sherpa_single_log "$f" || continue
    sz="$(wc -c < "$f" | tr -d ' ')"
    rm -f -- "$f" && total=$(( total - sz ))
  done < <(
    for f in "$dir"/*.log; do
      sherpa_single_log "$f" || continue
      if [[ "${f##*/}" =~ ^(api|ingest-worker|answer-worker|mcp|caddy|convert|libreoffice|embed|codex)-([0-9]{8}-[0-9]{6})(-[0-9]+)?[.]log$ ]]; then
        printf '%s %s\n' "${BASH_REMATCH[2]}" "${f##*/}"
      fi
    done | sort
  )
}

# $1=ログファイル、$2=保持数（省略時 10）。同ファミリーの退避ファイル（$1 と同じ dir・stem・拡張子で、退避の命名規約に
# 厳密一致するものだけ＝無関係ファイルを消さないガード）を保持数超過分だけ古い順に削除する。
sherpa_prune_log_family() {
  local log="$1" dir base stem suffix keep f files=() count excess i
  keep="${2:-10}"
  case "$keep" in ''|*[!0-9]*) keep=10 ;; esac
  dir="$(dirname "$log")"
  base="$(basename "$log")"
  sherpa_log_dir_safe "$dir" || return 0
  case "$base" in
    api.log|ingest-worker.log|answer-worker.log|mcp.log|caddy.log|convert.log|libreoffice.log|embed.log|codex.log) ;;
    *) return 0 ;;
  esac
  case "$base" in
    *.*) suffix=".${base##*.}"; stem="${base%.*}" ;;
    *) suffix=""; stem="$base" ;;
  esac
  # 緩い glob（同 dir・同 stem・同拡張子）で候補を集めてから、退避ファイル名の厳密パターンで
  # 絞り込む（glob 展開は名前順＝タイムスタンプ順に揃うため、絞り込み後も古い順を保つ）。
  for f in "$dir"/"$stem"-*"$suffix"; do
    sherpa_single_log "$f" || continue
    local tail="${f##*/}"
    tail="${tail#"$stem"-}"
    if [[ "${tail%"$suffix"}" =~ ^[0-9]{8}-[0-9]{6}(-[0-9]+)?$ ]]; then files+=("$f"); fi
  done
  count="${#files[@]}"
  excess=$(( count - keep ))
  [ "$excess" -gt 0 ] || return 0
  i=0
  for f in "${files[@]}"; do
    i=$((i + 1))
    [ "$i" -le "$excess" ] || break
    rm -f -- "$f"
  done
}

# 取り込みワーカー（Python）が RUN_DIR/ingest_children/<pid> に置く子プロセスの控え（sherpa/ingest/child_registry.py）を読み、
# 持ち主のワーカーが死んでいて、かつ pid の起動時刻が控えと一致する子だけを止める（pid の再利用で無関係なプロセスを殺さない）。
# 控えの子が既に居ない／持ち主が生きている控えは触らない（居ない子の控えは消す）。止めた件数を標準出力へ出す。
sherpa_reap_ingest_children() {
  local dir="$RUN_DIR/ingest_children" f pid owner mode lstart cur n=0
  [ -d "$dir" ] || { echo 0; return 0; }
  for f in "$dir"/*; do
    [ -f "$f" ] || continue
    pid="$(sed -n 's/^pid=//p' "$f" 2>/dev/null | head -1)"
    owner="$(sed -n 's/^owner=//p' "$f" 2>/dev/null | head -1)"
    mode="$(sed -n 's/^mode=//p' "$f" 2>/dev/null | head -1)"
    lstart="$(sed -n 's/^lstart=//p' "$f" 2>/dev/null | head -1)"
    case "$pid$owner" in ''|*[!0-9]*) rm -f -- "$f"; continue ;; esac
    if [ -n "$(ps -o pid= -p "$owner" 2>/dev/null)" ]; then continue; fi
    cur="$(LC_ALL=C ps -o lstart= -p "$pid" 2>/dev/null | sed -e 's/^ *//' -e 's/ *$//')"
    if [ -n "$cur" ] && [ "$cur" = "$lstart" ]; then
      if [ "$mode" = "group" ]; then
        kill -KILL -- "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
      else
        kill -KILL "$pid" 2>/dev/null || true
      fi
      n=$(( n + 1 ))
    fi
    rm -f -- "$f"
  done
  echo "$n"
}
