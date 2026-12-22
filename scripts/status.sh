#!/usr/bin/env bash
# サーバーを構成するストア・プロセス・メモリの状態を1画面で表示する。
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
# shellcheck source=scripts/lib/run-common.sh
. "$ROOT/scripts/lib/run-common.sh"
# shellcheck source=scripts/lib/install_state.sh
. "$ROOT/scripts/lib/install_state.sh"
# 箱の名前の食い違いは警告だけ出して、起動に使う名前の箱を表示する。
sherpa_project || echo "ⓘ  起動に使う名前（${SHERPA_PROJECT:-不明}）の箱を表示します。" >&2

# 日本語を2桁、ASCIIを1桁として埋める。表示名は日本語・ASCIIだけの閉じた一覧。
display_width() {  # ロケールに依らず、UTF-8 の後続バイトを除いた数を文字数にする
  local text="$1" chars bytes cont
  bytes="$(printf '%s' "$text" | LC_ALL=C wc -c | tr -d ' ')"
  cont="$(printf '%s' "$text" | LC_ALL=C tr -cd '\200-\277' | LC_ALL=C wc -c | tr -d ' ')"
  chars=$((bytes - cont))
  printf '%s\n' $((chars + (bytes - chars) / 2))
}

pad() {  # $1=文字列 $2=表示幅
  local text="$1" target="$2" width spaces
  width="$(display_width "$text")"
  spaces=$((target - width))
  [ "$spaces" -lt 1 ] && spaces=1
  printf '%s%*s' "$text" "$spaces" ''
}

status_row() {  # $1=印 $2=名前 $3=説明
  printf '  '
  pad "$1" 9
  pad "$2" 22
  printf '%s\n' "$3"
}

memory_row() {  # $1=項目 $2=値
  printf '  '
  pad "$1" 32
  printf '%s\n' "$2"
}

set_store_result() {  # $1=変数の接頭辞 $2=印 $3=説明
  printf -v "${1}_mark" '%s' "$2"
  printf -v "${1}_desc" '%s' "$3"
}

probe_store() {  # $1=変数の接頭辞 $2=composeサービス名
  local prefix="$1" svc="$2" cid state health
  cid="$(sherpa_compose ps -q "$svc" 2>/dev/null || true)"
  if [ -z "$cid" ]; then
    set_store_result "$prefix" "[停止]" "コンテナが起動していません"
    return
  fi
  state="$(docker inspect -f '{{.State.Status}}' "$cid" 2>/dev/null || echo unknown)"
  health="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}-{{end}}' "$cid" 2>/dev/null || echo -)"
  if [ "$state" = "running" ] && { [ "$health" = "healthy" ] || [ "$health" = "-" ]; }; then
    set_store_result "$prefix" "[OK]" "動いています"
  else
    set_store_result "$prefix" "[注意]" "動いていますが、準備が整っていません"
  fi
}

postgres_mark="[不明]"; postgres_desc="状態を確認できません"
elasticsearch_mark="[不明]"; elasticsearch_desc="状態を確認できません"
neo4j_mark="[不明]"; neo4j_desc="状態を確認できません"
if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
  postgres_desc="Dockerを使えません"; elasticsearch_desc="$postgres_desc"; neo4j_desc="$postgres_desc"
elif ! docker info >/dev/null 2>&1; then
  postgres_mark="[停止]"; elasticsearch_mark="[停止]"; neo4j_mark="[停止]"
  postgres_desc="Dockerが起動していません"; elasticsearch_desc="$postgres_desc"; neo4j_desc="$postgres_desc"
else
  probe_store postgres postgres
  probe_store elasticsearch elasticsearch
  probe_store neo4j neo4j
fi

# systemd で常駐させているユニット（このフォルダを WorkingDirectory にしているもの）。pid ファイルで見つからないものだけに使う。
SD_UNITS="$(pkg_systemd_units)"
SD_TAB="$(printf '\t')"

# 役割（app・worker・answer・mcp）のユニットを探し、SD_UNIT・SD_STATE・SD_PID に入れる。無ければ 1。
sd_find() {
  local line unit role
  SD_UNIT=""; SD_STATE=""; SD_PID=""
  [ -n "$SD_UNITS" ] || return 1
  while IFS= read -r line; do
    unit="${line%%"$SD_TAB"*}"
    case "$unit" in
      *ingest*) role=worker ;;
      *answer*) role=answer ;;
      *mcp*) role=mcp ;;
      *) role=app ;;
    esac
    if [ "$role" = "$1" ]; then
      IFS="$SD_TAB" read -r SD_UNIT SD_STATE SD_PID <<< "$line"
      return 0
    fi
  done <<< "$SD_UNITS"
  return 1
}

# 「systemd の <ユニット>・プロセス番号 <MainPID>」（MainPID が取れないときは番号を省く）。
sd_where() {
  case "$SD_PID" in
    ''|0|*[!0-9]*) printf 'systemd の %s' "$SD_UNIT" ;;
    *) printf 'systemd の %s・プロセス番号 %s' "$SD_UNIT" "$SD_PID" ;;
  esac
}

# 止まっているユニット（起こし方の案内に使う）・ユニットの無いもの。
sd_stopped_app=""; sd_stopped_worker=""; sd_stopped_answer=""; sd_stopped_mcp=""; sd_missing=""
sd_stopped() {  # $1=役割 → 止まっていれば 0 を返して案内に足す
  [ "$SD_STATE" = active ] && return 1
  printf -v "sd_stopped_$1" ' %s' "$SD_UNIT"
  return 0
}

app_mark="[停止]"; app_desc="未起動"; app_pid=""
if app_pid="$(live_matching_pid "$APP_PID_FILE" "$APP_PROC_NEEDLE")"; then
  if healthz_ok; then
    app_mark="[OK]"; app_desc="動いています（プロセス番号 ${app_pid}・応答あり）"
  else
    app_mark="[注意]"; app_desc="動いていますが応答がありません（プロセス番号 ${app_pid}）"
  fi
else
  app_rc=$?
  if [ "$app_rc" = 2 ]; then
    app_desc="古いプロセス番号が残っています（make stopで整理できます）"
  elif [ -f "$APP_PID_FILE" ]; then
    app_desc="プロセス番号の記録だけが残っています"
  fi
fi

if [ "$app_mark" = "[停止]" ] && [ -n "$SD_UNITS" ]; then
  if ! sd_find app; then
    sd_missing="${sd_missing}${sd_missing:+・}アプリ"
  elif sd_stopped app; then
    app_desc="止まっています（systemd の ${SD_UNIT}・状態 ${SD_STATE}）"
  elif healthz_ok; then
    app_mark="[OK]"; app_desc="動いています（$(sd_where)・応答あり）"
  else
    app_mark="[注意]"; app_desc="動いていますが応答がありません（$(sd_where)）"
  fi
fi

worker_mark="[停止]"; worker_desc="未起動"; worker_pid=""; active_world=""
if worker_pid="$(live_matching_pid "$WORKER_PID_FILE" "$WORKER_PROC_NEEDLE")"; then
  worker_mark="[OK]"; worker_desc="動いています（プロセス番号 ${worker_pid}）"
  if [ -f "$WORKER_STATE_FILE" ]; then
    active_world="$(awk -F '\t' '$1 == "run" {print $2; exit}' "$WORKER_STATE_FILE" 2>/dev/null || true)"
  fi
else
  worker_rc=$?
  if [ "$worker_rc" = 2 ]; then
    worker_desc="古いプロセス番号が残っています（make stopで整理できます）"
  fi
fi

if [ "$worker_mark" = "[停止]" ] && [ -n "$SD_UNITS" ]; then
  if ! sd_find worker; then
    sd_missing="${sd_missing}${sd_missing:+・}取り込みワーカー"
  elif sd_stopped worker; then
    worker_desc="止まっています（systemd の ${SD_UNIT}・状態 ${SD_STATE}）"
  else
    worker_mark="[OK]"; worker_desc="動いています（$(sd_where)）"
    if [ -f "$WORKER_STATE_FILE" ]; then
      active_world="$(awk -F '\t' '$1 == "run" {print $2; exit}' "$WORKER_STATE_FILE" 2>/dev/null || true)"
    fi
  fi
fi

answer_mark="[停止]"; answer_desc="未起動（チャットの回答を受け付けません）"
if answer_pid="$(live_matching_pid "$ANSWER_PID_FILE" "$ANSWER_PROC_NEEDLE")"; then
  answer_mark="[OK]"; answer_desc="動いています（プロセス番号 ${answer_pid}）"
elif [ "$?" = 2 ]; then
  answer_desc="古いプロセス番号が残っています（make stopで整理できます）"
fi

if [ "$answer_mark" = "[停止]" ] && [ -n "$SD_UNITS" ]; then
  if ! sd_find answer; then
    sd_missing="${sd_missing}${sd_missing:+・}回答のワーカー"
  elif sd_stopped answer; then
    answer_desc="止まっています（systemd の ${SD_UNIT}・状態 ${SD_STATE}・チャットの回答を受け付けません）"
  else
    answer_mark="[OK]"; answer_desc="動いています（$(sd_where)）"
  fi
fi

mcp_mark="[停止]"; mcp_desc="未起動"; mcp_pid=""
mcp_state="$(mcp_window_state)"
mcp_taken="そのポート（127.0.0.1:${SHERPA_MCP_HTTP_PORT:-8765}）を道具のサーバーでない別のものが使っています"
if mcp_pid="$(live_matching_pid "$MCP_PID_FILE" "$MCP_PROC_NEEDLE")"; then
  case "$mcp_state" in
    window) mcp_mark="[OK]"; mcp_desc="動いています（プロセス番号 ${mcp_pid}・応答あり）" ;;
    other) mcp_mark="[注意]"; mcp_desc="${mcp_taken}（プロセス番号 ${mcp_pid}）" ;;
    *) mcp_mark="[注意]"; mcp_desc="動いていますが応答がありません（プロセス番号 ${mcp_pid}）" ;;
  esac
else
  mcp_rc=$?
  if [ "$mcp_state" = window ]; then
    mcp_mark="[OK]"; mcp_desc="応答しています（このコマンドの管理外・systemd など）"
  elif [ "$mcp_state" = other ]; then
    mcp_mark="[注意]"; mcp_desc="$mcp_taken"
  elif [ "$mcp_rc" = 2 ]; then
    mcp_desc="古いプロセス番号が残っています（make stopで整理できます）"
  fi
fi
if [ -z "$mcp_pid" ] && [ -n "$SD_UNITS" ]; then
  if ! sd_find mcp; then
    [ "$mcp_mark" = "[OK]" ] || sd_missing="${sd_missing}${sd_missing:+・}道具のサーバー"
  elif [ "$SD_STATE" != active ]; then
    if [ "$mcp_state" != window ]; then
      sd_stopped mcp
      [ "$mcp_state" = other ] || mcp_desc="止まっています（systemd の ${SD_UNIT}・状態 ${SD_STATE}）"
    fi
  else
    case "$mcp_state" in
      window) mcp_mark="[OK]"; mcp_desc="動いています（$(sd_where)・応答あり）" ;;
      other) mcp_mark="[注意]"; mcp_desc="${mcp_taken}（$(sd_where)）" ;;
      *) mcp_mark="[注意]"; mcp_desc="動いていますが応答がありません（$(sd_where)）" ;;
    esac
  fi
fi

sherpa_env_default SHERPA_LAN SHERPA_OCR_MODEL SHERPA_OCR_ONEDNN SHERPA_OCR_MAX_IMAGE_SIDE SHERPA_OCR_MAX_IMAGE_PIXELS   # OCR ワーカーの心拍は読み取りの設定ごとに引くので、同じ設定を読む
LAN="${LAN:-${SHERPA_LAN:-1}}"
caddy_mark="[停止]"; caddy_desc="未起動"
if [ "$LAN" != 1 ]; then
  caddy_mark="[未使用]"; caddy_desc="使っていない"
elif caddy_pid="$(live_matching_pid "$CADDY_PID_FILE" "$CADDY_PROC_NEEDLE")"; then
  caddy_mark="[OK]"; caddy_desc="動いています（プロセス番号 ${caddy_pid}）"
else
  caddy_rc=$?
  if [ "$caddy_rc" = 2 ]; then
    caddy_desc="古いプロセス番号が残っています（make stopで整理できます）"
  elif [ -f "$CADDY_PID_FILE" ]; then
    caddy_desc="プロセス番号の記録だけが残っています"
  fi
fi

sherpa_env_default SHERPA_PG_DSN DATABASE_URL PGHOST PGPORT PGDATABASE PGUSER PGPASSWORD POSTGRES_PASSWORD   # ワーカーの確かめはワーカーと同じ DB の接続先で行う
PYTHON_BIN="${SHERPA_VENV:-$ROOT/.venv}/bin/python"
[ -x "$PYTHON_BIN" ] || PYTHON_BIN="${PYTHON_BIN_FALLBACK:-python3}"
ocr_probe="$(
"$PYTHON_BIN" - 2>/dev/null <<'PY' || printf 'ERROR'
import os
import signal

os.environ.update({
    "PGCONNECT_TIMEOUT": "2",
    "PGOPTIONS": "-c statement_timeout=2000",
    "SHERPA_PG_POOL_TIMEOUT": "2",
})


def _expired(_signum, _frame):
    raise TimeoutError


try:
    from sherpa.ingest import ocr_engine
    from sherpa.store import ocr_jobs
    signal.signal(signal.SIGALRM, _expired)
    signal.setitimer(signal.ITIMER_REAL, 3)
    rows = ocr_jobs.worker_availability_summary(ocr_engine.profile_hash())["workers"] or []
    signal.setitimer(signal.ITIMER_REAL, 0)
except Exception:
    print("ERROR")
else:
    available = sum(1 for row in rows if row.get("available") is True)
    unavailable = len(rows) - available
    unloaded = sum(1 for row in rows if (row.get("metadata") or {}).get("idle_unloaded"))
    note = f"・うち {unloaded}台は待機中（モデルを解放済み）" if unloaded else ""
    if not rows:
        print("NONE")
    elif unavailable:
        print(f"WARN|動作可能 {available}台・確認が必要 {unavailable}台{note}")
    else:
        print(f"OK|{available}台が動作可能です{note}")
PY
)"
case "$ocr_probe" in
  OK\|*) ocr_mark="[OK]"; ocr_desc="${ocr_probe#OK|}" ;;
  WARN\|*) ocr_mark="[注意]"; ocr_desc="${ocr_probe#WARN|}" ;;
  NONE) ocr_mark="[停止]"; ocr_desc="未起動" ;;
  *) ocr_mark="[不明]"; ocr_desc="状態を確認できません" ;;
esac

# 回答のワーカーのプロセスがいるときだけ、受付と同じ判定（同じ版の心拍）を見る。DB に届かないときは見たままにする。
answer_unready=""
if [ "$answer_mark" = "[OK]" ]; then
  answer_probe="$(
"$PYTHON_BIN" - 2>/dev/null <<'PY' || printf 'ERROR'
import os
import signal

os.environ.update({
    "PGCONNECT_TIMEOUT": "2",
    "PGOPTIONS": "-c statement_timeout=2000",
    "SHERPA_PG_POOL_TIMEOUT": "2",
})


def _expired(_signum, _frame):
    raise TimeoutError


try:
    from sherpa import health
    signal.signal(signal.SIGALRM, _expired)
    signal.setitimer(signal.ITIMER_REAL, 3)
    health._ping_answer_worker()
    signal.setitimer(signal.ITIMER_REAL, 0)
except health._WorkerMissing:
    print("NG")
except Exception:
    print("ERROR")
else:
    print("OK")
PY
)"
  if [ "$answer_probe" = NG ]; then
    answer_mark="[注意]"; answer_desc="プロセスはいますが回答を受け付けていません（版の不一致か心拍切れ）"; answer_unready=1
  fi
fi

down_names=""
add_down() { down_names="${down_names}${down_names:+・}$1"; }
case "$postgres_mark" in "[OK]") ;; *) add_down "PostgreSQL" ;; esac
case "$elasticsearch_mark" in "[OK]") ;; *) add_down "Elasticsearch" ;; esac
case "$neo4j_mark" in "[OK]") ;; *) add_down "Neo4j" ;; esac
case "$app_mark" in "[OK]") ;; *) add_down "アプリ" ;; esac
case "$worker_mark" in "[OK]") ;; *) add_down "取り込みワーカー" ;; esac
case "$answer_mark" in "[OK]") ;; *) add_down "回答のワーカー" ;; esac
case "$mcp_mark" in "[OK]") ;; *) add_down "道具のサーバー" ;; esac
case "$caddy_mark" in "[OK]"|"[未使用]") ;; *) add_down "Caddy" ;; esac
case "$ocr_mark" in "[OK]") ;; *) add_down "OCRワーカー" ;; esac

if [ -z "$down_names" ]; then
  echo "すべて動いています"
else
  echo "止まっているもの: $down_names"
fi

echo ""
echo "=== サーバー ==="
status_row "$postgres_mark" "PostgreSQL" "$postgres_desc"
status_row "$elasticsearch_mark" "Elasticsearch" "$elasticsearch_desc"
status_row "$neo4j_mark" "Neo4j" "$neo4j_desc"
status_row "$app_mark" "アプリ" "$app_desc"
status_row "$worker_mark" "取り込みワーカー" "$worker_desc"
status_row "$answer_mark" "回答のワーカー" "$answer_desc"
status_row "$mcp_mark" "道具のサーバー" "$mcp_desc"
status_row "$caddy_mark" "Caddy" "$caddy_desc"
status_row "$ocr_mark" "OCRワーカー" "$ocr_desc"
status_row "[情報]" "開く場所" "$CHAT_URL"

if [ -n "$active_world" ]; then
  echo ""
  echo "取り込み中: ${active_world}（詳しくは make ingest-status）"
fi

# shellcheck source=scripts/lib/mem_budget.sh
. "$ROOT/scripts/lib/mem_budget.sh"
mem_budget_load_env
mem_budget_detect
mem_budget_compute "$MB_TOTAL_DETECTED"
echo ""
echo "=== メモリの割り振り ==="
if [ "${VERBOSE:-0}" = 1 ]; then
  memory_row "項目" "割り振り"
  memory_row "全体" "$(awk -v v="$MB_TOTAL" 'BEGIN {printf "%.1f GB", v/1024}')"
  memory_row "OSと余裕" "$(awk -v v="$MB_OS" 'BEGIN {printf "%.1f GB", v/1024}')"
  memory_row "Elasticsearchの作業用" "$(awk -v v="$MB_ES_HEAP" 'BEGIN {printf "%.2f GB", v/1024}')"
  memory_row "Elasticsearchの上限" "$(awk -v v="$MB_ES_LIMIT" 'BEGIN {printf "%.2f GB", v/1024}')"
  memory_row "Neo4jの作業用" "$(awk -v v="$MB_NEO_HEAP" 'BEGIN {printf "%.1f GB", v/1024}')"
  memory_row "Neo4jの一時保存" "$(awk -v v="$MB_NEO_PC" 'BEGIN {printf "%.1f GB", v/1024}')"
  if [ "$MB_NEO_TX" = 0 ]; then
    memory_row "Neo4jの1回の書き込み" "上限なし"
  else
    memory_row "Neo4jの1回の書き込み" "$(awk -v v="$MB_NEO_TX" 'BEGIN {printf "%.1f GB", v/1024}')"
  fi
  memory_row "LibreOffice 1本" "$(awk -v v="$MB_LO" 'BEGIN {printf "%.1f GB", v/1024}')"
  memory_row "OCRワーカーの上限" "$(awk -v v="$MB_OCR" -v w="$MB_OCR_WORKERS" -v ww="$MB_OCR_WORKERS_WANTED" -v f="$MB_OCR_FIXED" -v au="$MB_OCR_AUTO" \
    'BEGIN {printf "%.1f GB%s%s", v/1024, (au ? sprintf(" × %d本（自動）", w) : ((w > 1 || ww > 1) ? sprintf(" × %d本", w) : "")), (f ? "（指定値）" : "")}')"
  memory_row "残り" "$(awk -v v="$MB_REST" 'BEGIN {printf "%.1f GB", v/1024}')"
  echo "  注意: 残りはアプリ・取り込みワーカー・LibreOffice・PostgreSQLで使う目安です。"
else
  awk -v t="$MB_TOTAL" -v r="$MB_REST" -v o="$MB_OCR" -v w="$MB_OCR_WORKERS" \
    'BEGIN {printf "  全体 %.1f GB・OCR 上限 %.1f GB × %d本・残りの目安 %.1f GB\n", t/1024, o/1024, w, r/1024}'
  echo "  内訳: make status-full"
fi
if [ "$MB_REST" -lt 4096 ]; then
  echo "  注意: 残りが少ないため、メモリを増やすかOCRを止めてください。"
fi
if [ "${MB_OCR_WORKERS_WANTED:-1}" -gt "${MB_OCR_WORKERS_MEM:-1}" ]; then
  echo "  注意: OCRワーカーは ${MB_OCR_WORKERS_WANTED}本の希望を、メモリが足りないため ${MB_OCR_WORKERS_MEM}本に減らしました。"
fi
if [ -n "$MB_NEO_NOTE" ]; then
  echo "  注意: 読めない設定を無視しました: ${MB_NEO_NOTE}（4g・4096mのように単位を付けてください）。"
fi
mem_budget_resources | sed 's/^/  /'

echo ""
echo "=== CPUの割り振り ==="
if [ -z "$MB_CPU_TOTAL" ]; then
  echo "  CPUの数が取れないため、割り振りは行いません（OCRは SHERPA_OCR_CPUS・SHERPA_OCR_THREADS に書いた値だけを使います）。"
else
  memory_row "項目" "割り振り"
  memory_row "全体（機械とDockerの小さい方）" "${MB_CPU_TOTAL} 個"
  memory_row "OCRワーカー1本の上限" "${MB_OCR_CPUS} 個"
  memory_row "OCRワーカー1本のスレッド" "${MB_OCR_THREADS}"
  memory_row "OCRワーカーの本数" "${MB_OCR_WORKERS} 本$([ "$MB_OCR_AUTO" = 1 ] && echo "（自動）")"
  memory_row "他に残す" "$(awk -v c="$MB_CPU_TOTAL" -v u="$MB_OCR_CPUS" -v w="$MB_OCR_WORKERS" 'BEGIN {l = c - u * w; printf "%d 個", (l < 0 ? 0 : l)}')"
  if [ "$MB_OCR_WORKERS_CPU_CUT" = 1 ] && [ "$MB_OCR_AUTO" != 1 ]; then
    echo "  注意: OCRワーカーは ${MB_OCR_WORKERS_MEM}本を、CPUが足りないため ${MB_OCR_WORKERS}本に減らしました。"
  fi
fi
if [ -n "$MB_CPU_NOTE" ]; then
  echo "  注意: ${MB_CPU_NOTE}。"
fi

# 起動した各コンテナが読み込んだ版を確認する。
ocr_code_note=""
_app_ver="$(tr -d '[:space:]' < "$ROOT/VERSION" 2>/dev/null || true)"
_app_commit="$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || true)"
case "$_app_ver" in *+*) ;; *) [ -n "$_app_commit" ] && _app_ver="$_app_ver+$_app_commit" ;; esac
_ocr_ids="$(sherpa_compose --profile ocr ps -q ocr-worker 2>/dev/null || true)"
if [ -n "$_ocr_ids" ]; then
  _ocr_python="${PYTHON_BIN:-python3}"
  if [ -x "$ROOT/.venv/bin/python" ]; then _ocr_python="$ROOT/.venv/bin/python"; fi
  _digest="$("$_ocr_python" "$ROOT/scripts/ocr/ocr_runtime.py" digest 2>/dev/null || true)"
  for _cid in $_ocr_ids; do
    _actual="$(docker inspect -f '{{index .Config.Labels "sherpa.code-version"}} {{index .Config.Labels "sherpa.code-digest"}}' "$_cid" 2>/dev/null || true)"
    if [ -z "$_digest" ] || [ "$_actual" != "$_app_ver $_digest" ]; then
      ocr_code_note="ワーカーのコードが古いか、版が不明です（アプリは ${_app_ver}） → make up"
      break
    fi
  done
fi

echo ""
echo "=== 案内 ==="
case "$postgres_mark$elasticsearch_mark$neo4j_mark" in
  "[OK][OK][OK]") ;;
  *) echo "  ストアを起動: make up（ログ: make logs）" ;;
esac
if [ -n "$SD_UNITS" ]; then
  sd_start="${sd_stopped_mcp}${sd_stopped_answer}${sd_stopped_app}${sd_stopped_worker}"
  [ -z "$sd_start" ] || echo "  止まっているものを起動: sudo systemctl start${sd_start}"
  [ -z "$answer_unready" ] || echo "  回答のワーカーを起こし直す: sudo systemctl restart sherpa-answer.service"
  [ -z "$sd_missing" ] || echo "  systemd のユニットがありません（${sd_missing}）: deploy/systemd のユニットを置いてください（docs/manual/40-運用.md「常駐起動（systemd）」）"
  [ "${mcp_state:-}" != other ] || echo "  道具のサーバーのポートを空ける: そのプログラムを止めるか、設定ファイルの SHERPA_MCP_HTTP_PORT を変えてから sudo systemctl restart sherpa-mcp.service"
elif [ "$app_mark" != "[OK]" ]; then
  echo "  全部を起動: make start"
elif [ "$worker_mark" != "[OK]" ]; then
  echo "  取り込みワーカーを起動: make restart-worker"
elif [ -n "$answer_unready" ]; then
  echo "  回答のワーカーを起こし直す: make restart"
elif [ "$answer_mark" != "[OK]" ]; then
  echo "  回答のワーカーを起動: make start（止まっているものだけ起動します）"
elif [ "${mcp_state:-}" = other ]; then
  echo "  道具のサーバーのポートを空ける: そのプログラムを止めるか、.env の SHERPA_MCP_HTTP_PORT を変えてから make start"
elif [ "$mcp_mark" != "[OK]" ]; then
  echo "  道具のサーバーを起動: make start（止まっているものだけ起動します）"
fi
[ "$caddy_mark" != "[停止]" ] || echo "  LAN公開を起動し直す: LAN=1 make start"
[ "$ocr_mark" = "[OK]" ] || echo "  OCRワーカーを起動: make up（モデルの準備: make ocr-models）"
[ -z "$ocr_code_note" ] || echo "  $ocr_code_note"
if [ -z "$down_names" ] && [ -z "$ocr_code_note" ]; then
  echo "  起動が必要なものはありません。"
fi
