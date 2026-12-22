#!/usr/bin/env bash
# 配布向けの起動一枚看板。初回も日常も同じ1コマンド（clone した人が最小手数で動かせること）。
#
#   ./scripts/start.sh            # serve モード（既定・本番相当。fixtures 非参照）
#   ./scripts/start.sh dev        # dev モード（fixtures 参照・開発用）
#   LAN=1 ./scripts/start.sh      # LAN 公開（0.0.0.0 で待受・平文 HTTP でログイン可・Caddy があれば HTTPS も起動）
#
# やること: 前提チェック → venv/依存（変更時だけ再インストール）→ PostgreSQL 起動確認＋検索ストアの並行起動
#           → 道具のサーバー（HTTP の窓口）・回答のワーカー・アプリ・取り込みワーカーをバックグラウンド起動（pid/log 管理・二重起動しない）→ URL と操作を案内。
# 前提が無いときは、原因と直し方を日本語で案内して止まります（非技術者向け）。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
# shellcheck source=scripts/lib/run-common.sh
. "$ROOT/scripts/lib/run-common.sh"
# shellcheck source=scripts/lib/install_state.sh
. "$ROOT/scripts/lib/install_state.sh"

# インストールの途中・展開しただけ・依存の記録との不一致なら、何かを作る前に起動を断る。
if ! pkg_install_guard; then
  exit 1
fi
# 復元が途中で止まっている箱では、何かを作る前に起動を断る。
# shellcheck source=scripts/lib/restore_state.sh
. "$ROOT/scripts/lib/restore_state.sh"
if ! restore_guard; then
  exit 1
fi

PY="${PYTHON_BIN:-python3}"
VENV="${SHERPA_VENV:-$ROOT/.venv}"
PORT="${SHERPA_PORT:-8000}"
# LAN 公開が既定（SHERPA_LAN 既定=1・ユーザー裁定 2026-09-04＝チームで使うサーバ製品のため）。
# このホストだけに閉じるときは LAN=0 make start（その場限り）か .env の SHERPA_LAN=0。
# 明示の LAN= が .env より優先（読み方の契約どおり）。
sherpa_warn_legacy_log_dir
# .env（SHERPA_ENV_FILE）にだけ SHERPA_LOG_DIR が残っている場合も端末に知らせる（値は表示しない）。
if [ -z "${SHERPA_LOG_DIR:-}" ] && [ -f "$(sherpa_dotenv_file)" ] \
   && grep -qE '^[[:space:]]*(export[[:space:]]+)?SHERPA_LOG_DIR=' "$(sherpa_dotenv_file)"; then
  echo "SHERPA_LOG_DIR はもう使いません。ログは ${RUN_DIR} に書きます" >&2
fi
sherpa_env_default SHERPA_LAN
LAN="${LAN:-${SHERPA_LAN:-1}}"

# モード引数（run-api.sh と同じ意味論・既定 serve）。
MODE="${1:-serve}"
case "$MODE" in
  dev|api|development) MODE="dev" ;;
  serve|prod|production|"") MODE="serve" ;;
  *)
    echo "usage: $0 [dev|serve]   (環境変数 LAN=1 で LAN 公開)" >&2
    exit 2
    ;;
esac

# .env の OPENAI_API_KEY を見て、未設定/プレースホルダなら案内する（起動はブロックしない）。
check_openai_key() {
  # 読み方は run-common に一本化（SHERPA_ENV_FILE 対応・明示指定 ＞ .env）。
  sherpa_env_default OPENAI_API_KEY
  case "${OPENAI_API_KEY:-}" in
    "" | "sk-REPLACE_ME" | "REPLACE_ME")
      cat <<'EOF'

ⓘ OpenAI API キーが未設定です（.env の OPENAI_API_KEY）。
  ・まずは画面を試すだけなら、このままで大丈夫です（チャットの AI 選択で「ローカル（Ollama）」を選ぶと動きます）。
  ・OpenAI / Codex（OpenAI）を使うときは、.env の OPENAI_API_KEY を実際のキーに設定してください:
      OPENAI_API_KEY=sk-...（あなたのキー）
    設定後に ./scripts/start.sh を再実行してください（Codex の認証もそのとき自動で済みます）。
EOF
      ;;
    *)
      # Codex CLI があれば API キーで認証しておく（通信なし・冪等・サブスク認証済みなら触らない）。
      sherpa_codex_ensure_auth || true
      ;;
  esac
}

# --- 前提チェック（原因と直し方を日本語で案内）---
echo "起動環境を確認しています…"
missing=0

if ! command -v "$PY" >/dev/null 2>&1; then
  cat >&2 <<EOF
✗ Python3 が見つかりません（コマンド: ${PY}）。
  Slouch の起動には Python3 が必要です。
  Ubuntu / WSL2 での導入例:
    sudo apt update && sudo apt install -y python3 python3-venv python3-pip
  導入できたか確認:  python3 --version
EOF
  missing=1
fi

# docker compose version はデーモンが止まっていても成功するので、到達性は docker info で見る
# （止まっていると待つことがあるため、timeout があれば上限を付ける）。
docker_reachable() {
  if command -v timeout >/dev/null 2>&1; then
    timeout 20 docker info >/dev/null 2>&1
  else
    docker info >/dev/null 2>&1
  fi
}

if ! command -v docker >/dev/null 2>&1; then
  cat >&2 <<'EOF'
✗ Docker が見つかりません。
  Slouch は DB・検索ストアを Docker で動かします。
  このリポジトリでは次で導入できます（Ubuntu/WSL2・sudo パスワードを1回入力）:
    make install-docker
  （または Docker Desktop を導入）。導入できたか確認:  docker --version
EOF
  missing=1
elif ! docker compose version >/dev/null 2>&1; then
  cat >&2 <<'EOF'
✗ Docker Compose が使えません。
  Docker Desktop / Docker Engine が起動しているか、Docker Compose が有効かを確認してください。
  （Docker Desktop の場合は、先にアプリを起動しておく必要があります）
  確認:  docker compose version
EOF
  missing=1
elif ! docker_reachable; then
  cat >&2 <<'EOF'
✗ Docker は入っていますが、Docker の本体（デーモン）に接続できません。
  macOS:  Docker Desktop を起動してください（open -a Docker）。メニューバーのクジラが動きを止めるまで待ちます。
  Linux:  sudo systemctl start docker
          起動しているのに繋がらないときは、docker を使う権限を確認してください
          （sudo usermod -aG docker "$USER" のあと、ログインし直す）。
  確認:  docker info
EOF
  missing=1
fi

if [ "$missing" != 0 ]; then
  echo "" >&2
  echo "上記を解消してから、もう一度 ./scripts/start.sh を実行してください。" >&2
  exit 1
fi

# --- 同時起動の直列化（軽いロック・trap で必ず解除）---
# 「既に起動しているか」の判定から「アプリ起動」までを1つのロックで直列化し、
# 2つの start.sh が同時に「起動していない」と判定して二重起動するレースを防ぐ（RV Med-1）。
mkdir -p "$RUN_DIR"
LOCK_DIR="$RUN_DIR/start.lock"
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  cat >&2 <<EOF
✗ 別の起動処理が進行中です（$LOCK_DIR が存在）。
  少し待ってから再実行してください。前回の起動が異常終了して残っている場合は削除してください:
    rmdir "$LOCK_DIR"
EOF
  exit 1
fi
trap 'rmdir "$LOCK_DIR" 2>/dev/null || true' EXIT

# --- 既に起動していれば二重起動しない（pid の所有者を検証してから判定・RV High-1） ---
# アプリ（Web）・取り込みワーカー・回答のワーカー・道具のサーバーは別々に止まりうる（make restart-web / make restart-worker）ため、足りないものだけ起動する。
app_running=0
worker_running=0
lp_rc=0
if pid="$(live_matching_pid "$APP_PID_FILE" "$APP_PROC_NEEDLE")"; then
  app_running=1
else
  lp_rc=$?
fi
if [ "$app_running" = 0 ] && [ "$lp_rc" = 2 ]; then
  echo "pid ファイルが古いため掃除します（プロセスには触れません・pid 再利用の疑い）。"
fi
if wpid="$(live_matching_pid "$WORKER_PID_FILE" "$WORKER_PROC_NEEDLE")"; then
  worker_running=1
elif [ -f "$WORKER_PID_FILE" ]; then
  rm -f "$WORKER_PID_FILE"
fi
answer_running=0
if apid="$(live_matching_pid "$ANSWER_PID_FILE" "$ANSWER_PROC_NEEDLE")"; then
  answer_running=1
elif [ -f "$ANSWER_PID_FILE" ]; then
  rm -f "$ANSWER_PID_FILE"
fi
# 道具のサーバー（HTTP の窓口）。
mcp_running=0
mcp_note=""
if mpid="$(live_matching_pid "$MCP_PID_FILE" "$MCP_PROC_NEEDLE")"; then
  mcp_running=1
  mcp_note="・道具のサーバー pid ${mpid}"
else
  [ -f "$MCP_PID_FILE" ] && rm -f "$MCP_PID_FILE"
  if mcp_window_ok; then
    mcp_running=1
    mcp_note="・道具のサーバーは管理の外で動作中"
    echo "道具のサーバーは管理の外で動いているもの（127.0.0.1:${SHERPA_MCP_HTTP_PORT:-8765}・systemd の sherpa-mcp.service など）を使います。"
  fi
fi
if [ "$app_running" = 1 ] && [ "$worker_running" = 1 ] && [ "$mcp_running" = 1 ] && [ "$answer_running" = 1 ]; then
  echo "Slouch は既に起動しています。"
  if [ "${VERBOSE:-0}" = 1 ]; then
    echo "  アプリ pid ${pid}・取り込みワーカー pid ${wpid}・回答のワーカー pid ${apid}${mcp_note}"
  fi
  echo "  開く場所: $CHAT_URL"
  echo "  状態: make status    停止: make stop    再起動: make restart"
  exit 0
fi
# pid ファイルの残骸（プロセスは死亡済み、または再利用された別プロセス）は掃除して起動を続ける。
[ "$app_running" = 1 ] || { [ -f "$APP_PID_FILE" ] && rm -f "$APP_PID_FILE"; }

# --- pid ファイルが無いのに healthz が既に応答している＝管理外の別サーバがこのポートを使っている ---
# （RV Med-1）。誤って「起動成功」と誤認しないよう、ここで止める。
if [ "$app_running" = 0 ] && healthz_ok; then
  cat >&2 <<EOF
✗ ポート ${PORT} で別のサーバが応答しています（この start.sh の管理外です）。
  make status で状況を確認し、必要なら該当プロセスを停止してから再実行してください。
EOF
  exit 1
fi

# バックグラウンド起動ヘルパ: 子プロセス自身が PID を書き、指定コマンドを exec する
# （exec で PID がそのコマンドに引き継がれる＝PID ファイルの pid = 実プロセスの pid）。
# setsid があれば新セッション化（起動元ターミナルを閉じても止まらない・PID=PGID=SID）。
# 無い環境（stock macOS 等）では nohup 単独にフォールバックする（RV High-2）。
# その場合 group kill（stop.sh の `kill -TERM -$pid`）は失敗し、単独 kill にフォールバックする
# 既存経路でそのまま正しく動く（exec 連鎖のため pid ファイルの pid = 実プロセスの pid は変わらない）。
# 戻る前に pid ファイルが書かれるまで待つ（上限 SHERPA_PIDFILE_WAIT 秒・既定 10）。書かれずに終わるか上限を過ぎたら、
# 起こしたプロセスを止めて pid ファイルを消し、非 0 を返す（呼び出し側は if / || の条件で使う）。
launch_bg() {  # $1=ログファイル  $2=pidファイル  $3...=exec するコマンドと引数
  local log="$1" pf="$2" bg deadline
  shift 2
  rm -f "$pf"
  local detach=setsid
  if ! command -v setsid >/dev/null 2>&1; then detach=nohup; fi
  "$detach" "$PYTHON_BIN" -m sherpa.log_stream "$log" \
    bash -c 'echo $$ > "$0" || exit 1; exec "$@"' "$pf" "$@" > /dev/null < /dev/null &
  bg=$!
  deadline=$(( $(date +%s) + ${SHERPA_PIDFILE_WAIT:-10} ))
  until [ -s "$pf" ]; do
    if ! kill -0 "$bg" 2>/dev/null; then
      [ -s "$pf" ] && return 0
      rm -f "$pf"
      return 1
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
      kill -KILL "$bg" 2>/dev/null || true
      wait "$bg" 2>/dev/null || true
      rm -f "$pf"
      return 1
    fi
    sleep 0.1
  done
}

# 起こしたプロセスが落ちたと判定したとき、同じプロセスグループに残った子を止めてから pid ファイルを消す。
drop_launched() {  # $1=pidファイル
  local pid
  pid="$(cat "$1" 2>/dev/null || true)"
  if [ -n "$pid" ]; then
    kill -TERM "-$pid" 2>/dev/null || true
  fi
  rm -f "$1"
}

# 取り込みワーカー（見張りのスクリプト）を起動する。ワーカーは依頼を 1 件処理するたびに終了し、見張りが起動し直す。
start_worker() {
  [ "${VERBOSE:-0}" != 1 ] || echo "取り込みワーカーを起動します（ログ: ${WORKER_LOG#$ROOT/}）..."
  if launch_bg "$WORKER_LOG" "$WORKER_PID_FILE" ./scripts/run-ingest-worker.sh "$MODE"; then
    sleep 2
    if live_pid "$WORKER_PID_FILE" >/dev/null; then
      return 0
    fi
  fi
  echo "" >&2
  echo "✗ 取り込みワーカーの起動に失敗しました。ログの末尾:" >&2
  sherpa_log_tail "$WORKER_LOG"
  drop_launched "$WORKER_PID_FILE"
  return 1
}

# 回答のワーカー（チャットの回答を実行する）を起動する。起動の直後に落ちていないかだけ確かめる（受付は心拍で生死を見る）。
start_answer_worker() {
  [ "${VERBOSE:-0}" != 1 ] || echo "回答のワーカーを起動します（ログ: ${ANSWER_LOG#$ROOT/}）..."
  if launch_bg "$ANSWER_LOG" "$ANSWER_PID_FILE" ./scripts/run-answer-worker.sh "$MODE"; then
    sleep 2
    if live_pid "$ANSWER_PID_FILE" >/dev/null; then
      return 0
    fi
  fi
  echo "" >&2
  echo "✗ 回答のワーカーの起動に失敗しました。ログの末尾:" >&2
  sherpa_log_tail "$ANSWER_LOG"
  drop_launched "$ANSWER_PID_FILE"
  return 1
}

# 道具のサーバー（HTTP の窓口）を起動し、127.0.0.1 で応答するまで待つ（既定 30 秒）。応答しなければ止めて失敗を返す。
start_mcp() {
  local deadline mpid
  case "$(mcp_window_state)" in
    window)
      echo "道具のサーバーは管理の外で動いているもの（127.0.0.1:${SHERPA_MCP_HTTP_PORT:-8765}・systemd の sherpa-mcp.service など）を使います。"
      return 0
      ;;
    other)
      echo "✗ 道具のサーバーのポート（127.0.0.1:${SHERPA_MCP_HTTP_PORT:-8765}）を、道具のサーバーでない別のものが使っています。" >&2
      echo "  そのプログラムを止めるか、.env の SHERPA_MCP_HTTP_PORT を空いているポートに変えてください。" >&2
      return 1
      ;;
  esac
  [ "${VERBOSE:-0}" != 1 ] || echo "道具のサーバーを起動します（ログ: ${MCP_LOG#$ROOT/}）..."
  if ! launch_bg "$MCP_LOG" "$MCP_PID_FILE" ./scripts/run-mcp.sh "$MODE"; then
    echo "" >&2
    echo "✗ 道具のサーバーの起動に失敗しました。ログの末尾:" >&2
    sherpa_log_tail "$MCP_LOG"
    return 1
  fi
  deadline=$(( $(date +%s) + ${SHERPA_MCP_WAIT:-30} ))
  until mcp_window_ok; do
    if ! live_pid "$MCP_PID_FILE" >/dev/null || [ "$(date +%s)" -ge "$deadline" ]; then
      echo "" >&2
      echo "✗ 道具のサーバーの起動に失敗しました。ログの末尾:" >&2
      sherpa_log_tail "$MCP_LOG"
      if mpid="$(live_pid "$MCP_PID_FILE")"; then
        kill -TERM "-$mpid" 2>/dev/null || kill -TERM "$mpid" 2>/dev/null || true
      fi
      drop_launched "$MCP_PID_FILE"
      return 1
    fi
    sleep 1
  done
  if ! live_matching_pid "$MCP_PID_FILE" "$MCP_PROC_NEEDLE" >/dev/null; then
    echo "✗ 道具のサーバーのポートは応答しましたが、起動したプロセス（pid ファイル）と一致しません。make status で確認してください。" >&2
    return 1
  fi
  return 0
}

# --- Python 環境（依存は requirements.txt / constraints.txt のハッシュが変わった時だけ再インストール）---
if [ ! -x "$VENV/bin/python" ]; then
  if pkg_install_recorded; then
    echo "✗ インストール済みの環境ですが、Python 環境（${VENV}）がありません。./install.sh を実行してください。" >&2
    exit 1
  fi
  echo "Python 環境を作成します: $VENV"
  . "$ROOT/scripts/lib/req_hash.sh"
  venv_py="$(slouch_venv_interpreter "$PY")"
  "$venv_py" -m venv "$VENV"
fi

# ハッシュ計算は sha256sum（stock macOS に無い）を避け、既に前提にしている Python で行う（RV High-2）。
# requirements.txt と constraints.txt の両方を連結してハッシュする（由来: 2026-07-13-横断レビュー対応.md
# R6a・constraints のピン更新だけでは requirements.txt が無変更のため再インストールが走らない穴を塞ぐ）。
REQ_HASH_FILE="$VENV/.requirements.sha256"
# shellcheck source=scripts/lib/req_hash.sh
. "$ROOT/scripts/lib/req_hash.sh"
CUR_HASH="$(req_hash "$VENV/bin/python")"
if pkg_install_recorded; then
  # インストール済みの環境では、依存は ./install.sh が管理する（起動では入れない・上げない）。
  [ "${VERBOSE:-0}" != 1 ] || echo "依存関係は ./install.sh が管理しています（起動では入れません）。"
elif [ ! -f "$REQ_HASH_FILE" ] || [ "$(cat "$REQ_HASH_FILE" 2>/dev/null || true)" != "$CUR_HASH" ]; then
  echo "依存関係をインストールします（requirements.txt / constraints.txt の変更を検出）..."
  # Tree-sitter（本体＋文法 8 種）はビルドへ進ませずホイールだけを入れる（パッケージ名だけに限る）。
  "$VENV/bin/python" -m pip install \
    --only-binary tree-sitter,tree-sitter-java,tree-sitter-c-sharp,tree-sitter-c,tree-sitter-javascript,tree-sitter-bash,tree-sitter-css,tree-sitter-embedded-template \
    -r requirements.txt -c constraints.txt
  echo "$CUR_HASH" > "$REQ_HASH_FILE"
else
  [ "${VERBOSE:-0}" != 1 ] || echo "依存関係は最新です（requirements.txt / constraints.txt 変更なし・インストールを省略）。"
fi

# 以降の起動で使う Python は venv 側。
export PYTHON_BIN="$VENV/bin/python"
export SHERPA_PORT="$PORT"

# --- アプリは動いていて、取り込みワーカー・道具のサーバー・回答のワーカーのどれかが止まっている（make restart-worker など）: 止まっているものだけ起動する ---
if [ "$app_running" = 1 ]; then
  part_rc=0
  if [ "$mcp_running" = 0 ]; then
    if start_mcp; then echo "道具のサーバーを起動しました（アプリは起動済みのまま）。"; else part_rc=1; fi
  fi
  if [ "$answer_running" = 0 ]; then
    if start_answer_worker; then echo "回答のワーカーを起動しました（アプリは起動済みのまま）。"; else part_rc=1; fi
  fi
  if [ "$worker_running" = 0 ]; then
    start_worker || exit 1
    echo "取り込みワーカーを起動しました（アプリは起動済みのまま）。"
  fi
  echo ""
  echo "  開く場所: $CHAT_URL"
  echo "  状態: make status"
  exit "$part_rc"
fi

# --- 本番（SHERPA_ENV=production）は、起動の前に本番の検査（make prod-check と同じ）を自動で行う ---
sherpa_env_default SHERPA_ENV
case "$(printf '%s' "${SHERPA_ENV:-}" | tr '[:upper:]' '[:lower:]')" in
  prod|production)
    echo "本番の検査（check-production）を行います..."
    if ! SHERPA_ENV_FILE="$(sherpa_dotenv_file)" ./scripts/check-production.sh; then
      echo "" >&2
      echo "本番の検査で問題が見つかったため起動を中止しました。上の NG を直してから、もう一度 make start を実行してください。" >&2
      exit 1
    fi
    ;;
esac

# --- ポートの整合・占有検査（compose up の**前**）。不一致（compose 5433・アプリ 5432＝他人の DB へ繋ぐ）や
#     他プロセスの占有は起動後に気づくと分かりづらいので、ここで表を出して止める（原因と直し方は検査側が出す）。
if port_report="$(./scripts/checks/check-ports.sh --web)"; then
  [ "${VERBOSE:-0}" != 1 ] || printf '%s\n' "$port_report"
else
  printf '%s\n' "$port_report" >&2
  echo "" >&2
  echo "ポートの検査で問題が見つかったため起動を中止しました。上の「直し方」に従って設定ファイルを直し、再度 make start してください。" >&2
  exit 1
fi

# --- Codex CLI の固定版をそろえる（tools/codex/）。管理者権限不要・冪等。ネットワーク不可・対象外
#     OS/CPU の場合は codex_install.sh が日本語で警告するだけで、起動は止めない（設計どおり）。
./scripts/install/codex_install.sh || true
# 初回導入では run-common.sh を読んだ時点で tools/codex/bin が無く PATH に載っていない。この後の
# API キー認証（sherpa_codex_ensure_auth）とサンドボックス点検が導入した固定版を見るよう、ここで足す。
if sherpa_codex_local_complete; then
  case ":$PATH:" in
    *":$ROOT/tools/codex/bin:"*) : ;;
    *) PATH="$ROOT/tools/codex/bin:$PATH"; export PATH ;;
  esac
fi

# --- Codex のサンドボックス（bubblewrap）前提の確認（Ubuntu の AppArmor・root 不要）。既存の
#     scripts/install/setup-codex-sandbox.sh check をそのまま使う（Linux 専用スクリプトのため Linux でのみ）。
#     自動修正はしない（root が要る）。問題が無ければ何も表示しない。
if [ "$(uname -s)" = "Linux" ]; then
  if ! sandbox_check_out="$(./scripts/install/setup-codex-sandbox.sh check 2>&1)"; then
    cat >&2 <<EOF

ⓘ Codex のサンドボックス（bubblewrap）の前提が整っていません（サンドボックス内のコマンドが失敗する可能性があります）。
${sandbox_check_out}

  直すには: sudo bash scripts/install/setup-codex-sandbox.sh apply（root 権限が要るため自動では直しません。起動はこのまま続けます）
EOF
  fi
fi

# --- メモリの割り振り（ES・Neo4j・OCR の上限を全体のメモリから決める）。結果は RUN_DIR/mem_budget.json にも書く ---
# shellcheck source=scripts/lib/mem_budget.sh
. "$ROOT/scripts/lib/mem_budget.sh"
mem_budget_load_env
mem_budget_apply
if [ -n "${MB_TOTAL:-}" ]; then
  budget_mode=--warnings
  [ "${VERBOSE:-0}" != 1 ] || budget_mode=--line
  mem_budget_line "$budget_mode"
  mem_budget_cpu_line "$budget_mode"
  mem_budget_resources "$budget_mode"
  mem_budget_write_json "$RUN_DIR/mem_budget.json" || true
fi

# --- PostgreSQL は必須。restart-web は稼働中のストアを作り直さない ---
echo "データベースと検索サービスを確認しています…"
keep_stores="${SHERPA_KEEP_RUNNING_STORES:-0}"
if [ "$keep_stores" = "1" ] && sherpa_compose ps --status running --services | grep -qx postgres; then
  [ "${VERBOSE:-0}" != 1 ] || echo "起動中の PostgreSQL をそのまま使います。"
else
  if [ "$keep_stores" = "1" ]; then
    sherpa_compose up -d --no-deps --no-recreate postgres
  else
    sherpa_compose up -d --no-deps postgres
  fi
fi
./scripts/install/bootstrap.sh --postgres

# 検索ストアは Compose の起動と疎通確認を合わせて時間を区切る。
start_search_store() {
  local limit="${SHERPA_STORE_WAIT:-120}"
  [ "$limit" != 0 ] || limit=3
  SHERPA_GATE_KILL_GRACE=1 "$PY" scripts/lib/portable_tools.py run-group "$limit" \
    ./scripts/install/bootstrap.sh --start-search "$1" || {
    echo "⚠ $1 の起動・応答を確認できません。Web は起動を続けます。make status で確認してください。" >&2
  }
}

start_search_store elasticsearch &
es_pid=$!
start_search_store neo4j &
neo_pid=$!
trap 'wait "$es_pid" "$neo_pid" ${mcp_pid:+"$mcp_pid"} || true; rmdir "$LOCK_DIR" 2>/dev/null || true' EXIT

# OpenAI API キーの案内（未設定でもブロックしない）
check_openai_key

# --- LAN 公開の bind 決定 ---
if [ "$LAN" = "1" ]; then
  export SHERPA_HOST="0.0.0.0"
  echo ""
  echo "LAN 公開モード: アプリを 0.0.0.0:${PORT} で待受します（同一ネットワークの他端末から到達可）。"
fi

echo "アプリとワーカーを起動しています…"
# --- 道具のサーバーの応答待ちはアプリの起動と並行する ---
mcp_up_rc=0
mcp_pid=
if [ "$mcp_running" = 0 ]; then
  start_mcp &
  mcp_pid=$!
fi
# --- 回答のワーカーを、アプリより先に起動する（アプリの受付は、同じ版の回答のワーカーの心拍が無ければ断る）。失敗してもアプリは起こす ---
answer_up_rc=0
if [ "$answer_running" = 0 ]; then
  start_answer_worker || answer_up_rc=1
fi

# --- アプリをバックグラウンド起動 ---
[ "${VERBOSE:-0}" != 1 ] || echo "Slouch アプリを起動します（モード: ${MODE}・ログ: ${APP_LOG#$ROOT/}）..."
if ! launch_bg "$APP_LOG" "$APP_PID_FILE" ./scripts/run-api.sh "$MODE"; then
  echo "" >&2
  echo "✗ アプリの起動に失敗しました。ログの末尾:" >&2
  sherpa_log_tail "$APP_LOG"
  exit 1
fi

# healthz が応答するまで待つ（既定30秒）。
APP_WAIT="${SHERPA_APP_WAIT:-30}"
app_deadline=$(( $(date +%s) + APP_WAIT ))
until healthz_ok; do
  # 起動途中でプロセスが死んだら、ログの末尾を見せて失敗終了する（pid ファイルの残骸も掃除）。
  if ! live_pid "$APP_PID_FILE" >/dev/null; then
    echo "" >&2
    echo "✗ アプリの起動に失敗しました。ログの末尾:" >&2
    sherpa_log_tail "$APP_LOG"
    drop_launched "$APP_PID_FILE"
    exit 1
  fi
  if [ "$(date +%s)" -ge "$app_deadline" ]; then
    echo "" >&2
    echo "✗ アプリの起動確認（healthz）が ${APP_WAIT}秒でタイムアウトしました。" >&2
    # タイムアウトした起動プロセスを残さない（RV Med-2）: 停止してから pid ファイルを消す。
    if pid="$(live_pid "$APP_PID_FILE")"; then
      echo "  起動したプロセス（pid ${pid}）を停止します..." >&2
      kill -TERM "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
      sleep 1
      if kill -0 "$pid" 2>/dev/null; then
        kill -KILL "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
      fi
    fi
    rm -f "$APP_PID_FILE"
    echo "  ログ末尾: ${APP_LOG#$ROOT/}" >&2
    sherpa_log_tail "$APP_LOG"
    exit 1
  fi
  sleep 1
done

# healthz が通っても、それが我々の起動した pid によるものかを最終確認する（RV Med-1: AND 判定）。
# 一致しなければ、別プロセスが同じポートで応答している（起動の途中で奪われた等）とみなし失敗させる。
if ! live_matching_pid "$APP_PID_FILE" "$APP_PROC_NEEDLE" >/dev/null; then
  cat >&2 <<EOF
✗ healthz は応答しましたが、起動した Slouch プロセス（pid ファイル）と一致しません。
  ポート ${PORT} を別プロセスが使っている可能性があります。make status で確認してください。
EOF
  exit 1
fi

# --- 取り込みワーカーを起動する（アプリが起動してから＝アプリが先に前の版の中断 run を整える）。動いていれば何もしない ---
worker_up_rc=0
if [ "$worker_running" = 0 ]; then
  start_worker || worker_up_rc=1
fi

# --- LAN 公開: Caddy（HTTPS）起動 or 平文 HTTP の警告 ---
HOSTNAME_SHORT="$(hostname 2>/dev/null || echo localhost)"
caddy_started=0
if [ "$LAN" = "1" ]; then
  if command -v caddy >/dev/null 2>&1 && [ -f "$ROOT/deploy/Caddyfile" ]; then
    if pid="$(live_matching_pid "$CADDY_PID_FILE" "$CADDY_PROC_NEEDLE")"; then
      [ "${VERBOSE:-0}" != 1 ] || echo "Caddy は既に起動しています（pid ${pid}）。"
      caddy_started=1
    else
      [ -f "$CADDY_PID_FILE" ] && rm -f "$CADDY_PID_FILE"
      [ "${VERBOSE:-0}" != 1 ] || echo "Caddy（リバースプロキシ/HTTPS）を起動します（ログ: ${CADDY_LOG#$ROOT/}）..."
      if launch_bg "$CADDY_LOG" "$CADDY_PID_FILE" caddy run --config "$ROOT/deploy/Caddyfile" \
         && sleep 2 && live_pid "$CADDY_PID_FILE" >/dev/null; then
        caddy_started=1
      else
        echo "⚠ Caddy の起動に失敗しました（ログ: ${CADDY_LOG#$ROOT/}）。" >&2
        echo "  443 バインドやローカルCA導入に管理者権限が要る場合があります。" >&2
        drop_launched "$CADDY_PID_FILE"
      fi
    fi
  else
    # Caddy 無し／設定無し ＝ 平文 HTTP で LAN 公開。2026-08-17 から serve モードでもこれで動く
    # （cookie の Secure は「HTTPS で来た要求にだけ」付く＝HTTP 公開ではログインできる。sherpa/routers/auth.py）。
    # 閉域網の社内 LAN はこの形が標準。HTTPS が要るのは LAN を信用しない場合だけ。
    cat >&2 <<EOF

ⓘ LAN 公開: 平文 HTTP で公開します（http://<このホストのIP>:${PORT}/ui/chat.html）。
   閉域網の社内 LAN ならこのままログインして使えます（cookie に Secure は付きません）。
   LAN を信用しない環境で暗号化したい場合は Caddy で HTTPS 化できます:
     1) https://caddyserver.com/ から caddy を導入
     2) cp deploy/Caddyfile.example deploy/Caddyfile して <host> を編集
     3) LAN=1 ./scripts/start.sh で自動起動（https://${HOSTNAME_SHORT}/）
EOF
  fi
fi

# OCR のビルドは Web の応答とプロセスを確認した後に行う。
ocr_up_rc=0
[ "$keep_stores" = "1" ] || ./scripts/ocr/ocr-up.sh || ocr_up_rc=$?
wait "$es_pid" "$neo_pid" || true
if [ -n "$mcp_pid" ]; then
  wait "$mcp_pid" || mcp_up_rc=1
fi
trap 'rmdir "$LOCK_DIR" 2>/dev/null || true' EXIT

# --- 起動完了の案内 ---
echo ""
if [ "$mcp_up_rc" = 0 ] && [ "$answer_up_rc" = 0 ] && [ "$worker_up_rc" = 0 ] && [ "$ocr_up_rc" = 0 ]; then
  echo "Slouch を起動しました。"
else
  echo "Slouch のアプリは起動しました。一部の機能は使えません。"
fi
echo "  開く場所: $CHAT_URL"
if [ "$LAN" = "1" ]; then
  if [ "$caddy_started" = 1 ]; then
    echo "  LAN(HTTPS): https://${HOSTNAME_SHORT}/ui/chat.html  （Caddy 経由・証明書はローカルCA）"
    echo "             （直接の http://<host>:${PORT} でも動きます。cookie の Secure は HTTPS 側にだけ付きます）"
  else
    echo "  LAN(HTTP):  http://<このホストのIP>:${PORT}/ui/chat.html"
  fi
  [ "${VERBOSE:-0}" != 1 ] || echo "  WSL2 から Windows LAN へ出すには追加設定が要ります（docs/manual/40-運用.md の「LAN 公開」）。"
fi
echo "  状態: make status    停止: make stop    再起動: make restart"
if [ "${VERBOSE:-0}" = 1 ]; then
  echo "  モード: ${MODE}    アプリだけ: make restart-web    取り込みワーカーだけ: make restart-worker"
  echo "  ログ: tail -f ${APP_LOG#$ROOT/} ${ANSWER_LOG#$ROOT/} ${WORKER_LOG#$ROOT/}"
fi
if [ "$mcp_up_rc" != 0 ]; then
  echo ""
  echo "【失敗】道具のサーバーを起動できませんでした（上の表示を確認）。アプリ本体は起動していますが、Codex の回答は失敗します。" >&2
  echo "  直してから make start を実行してください（動いているものはそのままで、止まっているものだけ起動します）。" >&2
  exit 1
fi
if [ "$answer_up_rc" != 0 ]; then
  echo ""
  echo "【失敗】回答のワーカーを起動できませんでした（上の表示を確認）。アプリ本体は起動していますが、チャットの回答は受け付けません。" >&2
  echo "  直してから make start を実行してください（動いているものはそのままで、止まっているものだけ起動します）。" >&2
  exit 1
fi
if [ "$worker_up_rc" != 0 ]; then
  echo ""
  echo "【失敗】取り込みワーカーを起動できませんでした（上の表示を確認）。アプリ本体は起動していますが、取り込みは進みません。" >&2
  echo "  直してから make restart-worker を実行してください。" >&2
  exit 1
fi
if [ "$ocr_up_rc" != 0 ]; then
  echo ""
  echo "【失敗】OCR ワーカーを起動・更新できませんでした（上の表示を確認）。アプリ本体は起動しています。" >&2
  echo "  直してから make up を実行してください。" >&2
  exit "$ocr_up_rc"
fi
