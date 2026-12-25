#!/usr/bin/env bash
# メモリの割り振り: ホストの全体のメモリ M から、Elasticsearch・Neo4j・OCR ワーカーの上限を決める（1 か所）。
# 設計: docs/design/operations.md「メモリの割り振り」。bash 3.2（macOS）と bash 5（Linux）の両方で動く。
#
# 使い方:
#   source して mem_budget_apply を呼ぶ（run-common.sh の sherpa_compose と start.sh が使う）。
#   直接実行: scripts/lib/mem_budget.sh [--total-mb N] [--cpus N] [--env | --line | --json]
#     --total-mb N  全体を N MB として計算する（検出しない）。--cpus N は CPU の数を N 個として計算する。
#     --env は export 行・--line は 1 行・--json は JSON。
#
# 規則（単位 MB・整数の切り捨て）:
#   OS と余裕    = max(1536, M の 10%)
#   ES ヒープ    = clamp(M の 5%, 512, 4096)   ES 上限（コンテナ）= ヒープ×2 + 1024（全体に入りきらない小さい機械は 512 まで下げる）
#   Neo4j ヒープ = clamp(M の 8%, 512, 4096)   Neo4j ページキャッシュ = clamp(M の 4%, 256, 2048)
#     SHERPA_NEO4J_HEAP_FIXED／SHERPA_NEO4J_PAGECACHE_FIXED（4g・4096m の形・.env）があればその値（自動との大小は問わない）。
#     LibreOffice・OCR は自動の値を引いて計算し、増やした分は「残り」から出る。
#   Neo4j 1 回の書き込み上限（dbms.memory.transaction.total.max）= Neo4j ヒープの 70%（Neo4j の既定と同じ）。
#     SHERPA_NEO4J_TX_MEMORY_MAX（10m 以上の 4g・2048m の形、または 0＝無制限・.env）があればその値。
#   LibreOffice  = clamp(M の 15%, 3072, 4096)（soffice 1 本の上限。残りが足りなければ減らす）
#   LibreOffice 本数 = 旧形式の先変換が同時に立てる soffice の上限。1 本は上の値で確保し、2 本目からは「残り」から 1 本ずつ引いて
#                  4096 以上残る範囲だけ増やす（希望の本数まで。残りの値そのものは変えない）。CPU の数には左右されない。
#                  希望 = SHERPA_LEGACY_WORKERS（0〜8・0 は 1 と数える）、読めなければ SHERPA_MD_WORKERS（1〜8）、それも無ければ 4
#   LibreOffice 1 回に渡す原本の合計 = 64MB（先変換が 1 回の起動にまとめる原本の大きさの上限。1 件で超えるものは単独で渡す）
#   OCR 上限     = min(基準の値, 他と LibreOffice を引いた残り)・256 未満にしない（1 本あたり。SHERPA_OCR_MEMORY_LIMIT は上限として扱い、自動の値より小さいときだけそれを使う）
#                  基準の値: 軽い設定なら 2048（ocr_limit_basis=model_small）、それ以外は clamp(M の 1/4, 4096, 8192)（formula）。
#                  軽い設定＝次の全部が成り立つとき（範囲外の数は Python 側 ocr_settings.py と同じく既定値として扱う。数字として読めない値・英数字以外を含む語は軽い設定にしない）:
#                    SHERPA_OCR_MODEL が small（未設定・空・未知の値を含む。medium・mobile 以外）／SHERPA_OCR_DET_LIMIT_TYPE が max（既定）／
#                    SHERPA_OCR_DET_LIMIT_SIDE_LEN が 1280 以下／SHERPA_OCR_MAX_IMAGE_SIDE が 2560 以下／
#                    SHERPA_OCR_MAX_IMAGE_PIXELS が 6000000 以下／SHERPA_OCR_REC_BATCH_SIZE が 1
#                    SHERPA_OCR_ONEDNN が 0（既定）／SHERPA_OCR_MAX_PIXELS が 40000000 以下／SHERPA_OCR_MAX_INPUT_BYTES が 67108864 以下
#                  SHERPA_OCR_MEMORY_FIXED を書いたときだけ、その値を自動の値より大きくても 1 本あたりの上限にする（残りを超えるときは警告）
#   OCR 本数     = SHERPA_OCR_WORKERS（既定 1）。2 本目以降は、他と LibreOffice を引いた残りから本数×上限を引いて 4096 以上残る範囲だけ増やし、足りなければ減らして警告する
#                  auto（前後の空白・大文字小文字は無視）は、メモリで決まる本数と CPU で決まる本数の小さい方いっぱいにする（減らした警告は出さず「（自動）」と表示。ocr_workers_auto=true）
#   残り         = M − OS − ES 上限 − Neo4j(ヒープ+キャッシュ) − LibreOffice − OCR 上限×本数（Web・取り込みワーカー・LibreOffice・PostgreSQL 用の目安）
# M は ホストの全体と Docker の全体（docker info の MemTotal）の小さい方。
# CPU（OCR だけを割り振る。C = ホストと Docker の CPU の数の小さい方。取れなければ割り振らない）:
#   OCR の取り分   = max(1, C/2)（残りの半分は ES・Neo4j・Web・取り込みワーカーに残す）
#   OCR 1 本の上限 = max(1, 取り分/本数)（compose の cpus）。SHERPA_OCR_CPUS があればその値（C が上限）
#   OCR 1 本のスレッド数 = 1 本の上限と同じ。SHERPA_OCR_THREADS があればその値（1 本の上限を超えない）。
#     SHERPA_OCR_THREADS だけを書いたときは、1 本の上限もその値にする
#   本数×1 本の上限が 取り分（SHERPA_OCR_CPUS か SHERPA_OCR_THREADS を書いたときは C）を超えるときは、本数を減らして警告する（1 本は常に許す）
# 表示: mem_budget_resources が機械と Docker のメモリ・CPU（docker info の NCPU）を並べ、Docker 側が明らかに小さいときだけ警告と上げ方を出す。

_mb_clamp() {  # $1=値 $2=下限 $3=上限
  local v="$1"
  [ "$v" -lt "$2" ] && v="$2"
  [ "$v" -gt "$3" ] && v="$3"
  echo "$v"
}

# 単位付きの値（4g・4096m・4096）を MB にする。読めなければ空。
_mb_parse() {
  local s
  s="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
  case "$s" in
    *[!0-9gmb]*|"") return 0 ;;
  esac
  s="${s%b}"
  case "$s" in
    *g) s="${s%g}"; case "$s" in ""|*[!0-9]*) return 0 ;; esac; echo $((s * 1024)) ;;
    *m) s="${s%m}"; case "$s" in ""|*[!0-9]*) return 0 ;; esac; echo "$s" ;;
    *[!0-9]*|"") return 0 ;;
    *) echo $((s / 1048576)) ;;
  esac
}

# ホストの全体のメモリ（MB）。取れなければ空。
mem_budget_host_mb() {
  local kb bytes
  if [ -r /proc/meminfo ]; then
    kb="$(awk '/^MemTotal:/{print $2; exit}' /proc/meminfo 2>/dev/null || true)"
    [ -n "$kb" ] && { echo $((kb / 1024)); return 0; }
  fi
  if command -v sysctl >/dev/null 2>&1; then
    bytes="$(sysctl -n hw.memsize 2>/dev/null || true)"
    case "$bytes" in ""|*[!0-9]*) ;; *) echo $((bytes / 1048576)); return 0 ;; esac
  fi
  return 0
}

# ホストの CPU の数。取れなければ空。
mem_budget_host_cpus() {
  local n=""
  if command -v nproc >/dev/null 2>&1; then
    n="$(nproc 2>/dev/null || true)"
  fi
  case "$n" in ""|*[!0-9]*)
    n="$(getconf _NPROCESSORS_ONLN 2>/dev/null || true)" ;;
  esac
  case "$n" in ""|*[!0-9]*)
    n="$(sysctl -n hw.ncpu 2>/dev/null || true)" ;;
  esac
  case "$n" in ""|*[!0-9]*) return 0 ;; esac
  echo "$n"
}

# Docker の「MemTotal NCPU」（1 回の docker info で取る）。macOS / Windows の Docker は VM の上限なのでホストより小さいことがある。
mem_budget_docker_info() {
  command -v docker >/dev/null 2>&1 || return 0
  if command -v timeout >/dev/null 2>&1; then
    timeout 20 docker info --format '{{.MemTotal}} {{.NCPU}}' 2>/dev/null || true
  else
    docker info --format '{{.MemTotal}} {{.NCPU}}' 2>/dev/null || true
  fi
}

# .env から取り込む設定（未設定のときだけ）。呼び出し側は sherpa_env_default を個別に呼ばずこれを使う。
mem_budget_load_env() {
  sherpa_env_default SHERPA_OCR_MEMORY_LIMIT SHERPA_OCR_MEMORY_FIXED SHERPA_OCR_WORKERS \
    SHERPA_OCR_MIN_FREE_MB SHERPA_OCR_CPUS SHERPA_OCR_THREADS \
    SHERPA_OCR_MODEL SHERPA_OCR_DET_LIMIT_TYPE SHERPA_OCR_DET_LIMIT_SIDE_LEN SHERPA_OCR_MAX_IMAGE_SIDE SHERPA_OCR_MAX_IMAGE_PIXELS SHERPA_OCR_REC_BATCH_SIZE \
    SHERPA_OCR_ONEDNN SHERPA_OCR_MAX_PIXELS SHERPA_OCR_MAX_INPUT_BYTES \
    SHERPA_NEO4J_HEAP_FIXED SHERPA_NEO4J_PAGECACHE_FIXED SHERPA_NEO4J_TX_MEMORY_MAX \
    SHERPA_LEGACY_WORKERS SHERPA_MD_WORKERS
}

# 設定値 $2 を MB にして、$3 MB 以上のときだけ MB_PARSED に入れて 0 を返す。読めない・小さすぎるときは 1 を返し、MB_NEO_NOTE に変数名 $1 を足す。
_mb_setting() {  # $1=変数名 $2=値 $3=下限 MB
  local parsed
  MB_PARSED=""
  parsed="$(_mb_parse "$2")"
  if [ -n "$parsed" ] && [ "$parsed" -ge "$3" ]; then
    MB_PARSED="$parsed"
    return 0
  fi
  MB_NEO_NOTE="${MB_NEO_NOTE:+${MB_NEO_NOTE}・}$1"
  return 1
}

# 1 以上の整数だけを通す（先頭の 0 は 10 進として読む）。読めなければ何も出さない。
_mb_posint() {
  case "$1" in ""|*[!0-9]*) return 0 ;; esac
  [ $((10#$1)) -ge 1 ] && echo $((10#$1))
  return 0
}

# 範囲 [$2, $3] の整数（前後の空白は無視）だけを通す。読めなければ何も出さない。
_mb_range() {
  local v
  v="$(_mb_norm "$1")"
  case "$v" in ""|*[!0-9]*) return 0 ;; esac
  [ "${#v}" -gt 3 ] && return 0
  v=$((10#$v))
  [ "$v" -ge "$2" ] && [ "$v" -le "$3" ] && echo "$v"
  return 0
}

# 前後の空白を除いて小文字にする。
_mb_norm() {
  local s
  s="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
  s="${s#"${s%%[![:space:]]*}"}"
  s="${s%"${s##*[![:space:]]}"}"
  printf '%s' "$s"
}

# 整数の設定 $1（環境変数名）が $5 以下なら 0 を返す。未設定・空・範囲 [$3, $4] の外は既定値 $2 で比べる（ocr_settings.env_int と同じ）。
# 数字として読めない値は 1 を返す（Python 側は全角の数字や区切りの下線も数として読むため、判定できない値は重い設定として扱う）。
_mb_ocr_setting_le() {  # $1=変数名 $2=既定値 $3=下限 $4=上限 $5=しきい値
  local v
  v="$(_mb_norm "${!1:-}")"
  v="${v#+}"
  case "$v" in
    "") v="$2" ;;
    *[!0-9]*) return 1 ;;
    *)
      v="${v#"${v%%[!0]*}"}"; [ -z "$v" ] && v=0
      if [ "${#v}" -gt 12 ]; then v="$2"; else v=$((10#$v)); { [ "$v" -ge "$3" ] && [ "$v" -le "$4" ]; } || v="$2"; fi ;;
  esac
  [ "$v" -le "$5" ]
}

# 語の設定 $1（環境変数名）が、重い値 $2（| 区切り）のどれでもなければ 0 を返す。未設定・空は 0。
# 英数字と - _ 以外を含む値は 1 を返す（Python 側の空白の外し方と揃えられないため、判定できない値は重い設定として扱う）。
_mb_ocr_word_not() {  # $1=変数名 $2=重い値の並び
  local v
  v="$(_mb_norm "${!1:-}")"
  case "$v" in "") return 0 ;; *[!a-z0-9_-]*) return 1 ;; esac
  case "|$2|" in *"|$v|"*) return 1 ;; esac
  return 0
}

# OCR の設定が「軽い」（実測で 1 本 2GB に収まると確かめた範囲）なら 0 を返す:
# small・検出の上限 max・長辺 1280 以下・画像の長辺 2560 以下・600 万画素以下・認識のバッチ 1・oneDNN 切・入力 4,000 万画素以下・入力 64MiB 以下。
_mb_ocr_light() {
  _mb_ocr_word_not SHERPA_OCR_MODEL "medium|mobile" || return 1
  _mb_ocr_word_not SHERPA_OCR_DET_LIMIT_TYPE "min" || return 1
  _mb_ocr_setting_le SHERPA_OCR_DET_LIMIT_SIDE_LEN 1280 64 8192 1280 || return 1
  _mb_ocr_setting_le SHERPA_OCR_MAX_IMAGE_SIDE 2560 256 16384 2560 || return 1
  _mb_ocr_setting_le SHERPA_OCR_MAX_IMAGE_PIXELS 6000000 262144 100000000 6000000 || return 1
  _mb_ocr_setting_le SHERPA_OCR_REC_BATCH_SIZE 1 1 64 1 || return 1
  _mb_ocr_setting_le SHERPA_OCR_ONEDNN 0 0 1 0 || return 1
  _mb_ocr_setting_le SHERPA_OCR_MAX_PIXELS 40000000 1000000 1000000000 40000000 || return 1
  _mb_ocr_setting_le SHERPA_OCR_MAX_INPUT_BYTES 67108864 1048576 2147483648 67108864 || return 1
  return 0
}

# 割り振りに使う CPU の数 MB_CPU_TOTAL: --cpus の指定 ＞ ホストと Docker の小さい方。どちらも取れなければ空。
mem_budget_cpu_total() {
  local c v
  c="$(_mb_posint "${MB_CPUS_GIVEN:-}")"
  if [ -z "$c" ]; then
    for v in "${MB_HOST_CPUS:-}" "${MB_DOCKER_CPUS:-}"; do
      v="$(_mb_posint "$v")"
      if [ -n "$v" ] && { [ -z "$c" ] || [ "$v" -lt "$c" ]; }; then c="$v"; fi
    done
  fi
  MB_CPU_TOTAL="$c"
  return 0
}

# OCR の CPU を決める（mem_budget_compute から呼ぶ。メモリで決めた本数 MB_OCR_WORKERS を CPU で更に減らすことがある）。
# MB_OCR_CPUS（1 本の上限）・MB_OCR_THREADS（1 本のスレッド数）・MB_OCR_WORKERS_CPU_CUT・MB_CPU_NOTE に入れる。
mem_budget_compute_cpu() {
  local c="$MB_CPU_TOTAL" w="$MB_OCR_WORKERS" auto=0 ucpus uthreads cpus="" threads="" ceiling maxw explicit=0
  MB_OCR_CPUS=""; MB_OCR_THREADS=""; MB_OCR_WORKERS_CPU_CUT=0; MB_CPU_NOTE=""
  ucpus="$(_mb_posint "${SHERPA_OCR_CPUS:-}")"
  uthreads="$(_mb_posint "${SHERPA_OCR_THREADS:-}")"
  [ -n "${SHERPA_OCR_CPUS:-}" ] && [ -z "$ucpus" ] && MB_CPU_NOTE="読めない SHERPA_OCR_CPUS を無視しました（1 以上の整数にしてください）"
  if [ -n "${SHERPA_OCR_THREADS:-}" ] && [ -z "$uthreads" ]; then
    MB_CPU_NOTE="${MB_CPU_NOTE:+${MB_CPU_NOTE}。}読めない SHERPA_OCR_THREADS を無視しました（1 以上の整数にしてください）"
  fi
  if [ -n "$c" ]; then auto=$((c / 2)); [ "$auto" -lt 1 ] && auto=1; fi
  if [ -n "$ucpus" ]; then cpus="$ucpus"; explicit=1
  elif [ -n "$uthreads" ]; then cpus="$uthreads"; explicit=1
  elif [ -n "$c" ]; then cpus=$((auto / w)); [ "$cpus" -lt 1 ] && cpus=1
  fi
  if [ -n "$c" ] && [ -n "$cpus" ]; then
    if [ "$cpus" -gt "$c" ]; then
      MB_CPU_NOTE="${MB_CPU_NOTE:+${MB_CPU_NOTE}。}OCR 1 本の CPU は機械の CPU の数 ${c} を超えられないため ${c} にしました"
      cpus="$c"
    fi
    ceiling="$auto"; [ "$explicit" = 1 ] && ceiling="$c"
    maxw=$((ceiling / cpus)); [ "$maxw" -lt 1 ] && maxw=1
    if [ "$w" -gt "$maxw" ]; then MB_OCR_WORKERS="$maxw"; MB_OCR_WORKERS_CPU_CUT=1; fi
  fi
  threads="${uthreads:-$cpus}"
  [ -z "$ucpus" ] && [ -n "$uthreads" ] && threads="$cpus"
  if [ -n "$threads" ] && [ -n "$cpus" ] && [ "$threads" -gt "$cpus" ]; then
    MB_CPU_NOTE="${MB_CPU_NOTE:+${MB_CPU_NOTE}。}OCR 1 本のスレッド数は CPU の上限 ${cpus} を超えられないため ${cpus} にしました"
    threads="$cpus"
  fi
  MB_OCR_CPUS="$cpus"; MB_OCR_THREADS="$threads"
  return 0
}

# 計算の結果を MB_* に入れる。$1=全体 MB。
# OCR 1 本あたりの上限 MB_OCR: 自動の値（決め方は MB_OCR_BASIS＝model_small か formula）。SHERPA_OCR_MEMORY_LIMIT は読める値で自動より小さいときだけ使う（MB_OCR_OVERRIDDEN=1）。
# SHERPA_OCR_MEMORY_FIXED は読める値なら自動より大きくても使う（MB_OCR_FIXED=1・こちらが優先）。
# OCR 本数 MB_OCR_WORKERS: SHERPA_OCR_WORKERS（既定 1）を、MB_REST が 4096 を切らない本数（MB_OCR_WORKERS_MEM）まで減らし、
# 更に CPU が足りなければ減らす（1 本は常に許す）。CPU は mem_budget_compute_cpu（OCR の CPU は MB_OCR_CPUS・MB_OCR_THREADS）。
mem_budget_compute() {
  local m="$1" ocr_default avail user pool parsed want maxw
  MB_TOTAL="$m"
  MB_OS=$((m / 10)); [ "$MB_OS" -lt 1536 ] && MB_OS=1536
  MB_ES_HEAP="$(_mb_clamp $((m * 5 / 100)) 512 4096)"
  MB_NEO_HEAP="$(_mb_clamp $((m * 8 / 100)) 512 4096)"
  MB_NEO_PC="$(_mb_clamp $((m * 4 / 100)) 256 2048)"
  es_pad="$(_mb_clamp $((m - MB_OS - MB_ES_HEAP * 2 - MB_NEO_HEAP - MB_NEO_PC - 256)) 512 1024)"
  MB_ES_LIMIT=$((MB_ES_HEAP * 2 + es_pad))
  avail=$((m - MB_OS - MB_ES_LIMIT - MB_NEO_HEAP - MB_NEO_PC))
  MB_LO="$(_mb_clamp $((m * 15 / 100)) 3072 4096)"
  [ "$MB_LO" -gt $((avail - 256)) ] && MB_LO=$((avail - 256))
  [ "$MB_LO" -lt 0 ] && MB_LO=0
  pool=$((avail - MB_LO))
  if _mb_ocr_light; then
    MB_OCR_BASIS=model_small; ocr_default=2048
  else
    MB_OCR_BASIS=formula; ocr_default="$(_mb_clamp $((m / 4)) 4096 8192)"
  fi
  [ "$ocr_default" -gt "$pool" ] && ocr_default="$pool"
  [ "$ocr_default" -lt 256 ] && ocr_default=256
  # 軽量モデル 1 本の実測枠。旧形式の変換と重なるときは実行時の空き判定で譲る。
  if [ "$MB_OCR_BASIS" = model_small ] && [ "$avail" -ge 3072 ] && [ "$ocr_default" -lt 1536 ] &&
     [ -n "$(_mb_posint "$(_mb_norm "${SHERPA_OCR_MIN_FREE_MB:-2048}")")" ]; then
    ocr_default=1536
  fi
  MB_OCR_OVERRIDDEN=0
  MB_OCR_FIXED=0
  MB_OCR="$ocr_default"
  user="${SHERPA_OCR_MEMORY_LIMIT:-}"
  if [ -n "$user" ]; then
    parsed="$(_mb_parse "$user")"
    if [ -n "$parsed" ] && [ "$parsed" -lt "$ocr_default" ]; then
      MB_OCR_OVERRIDDEN=1
      MB_OCR="$parsed"
    fi
  fi
  user="${SHERPA_OCR_MEMORY_FIXED:-}"
  if [ -n "$user" ]; then
    parsed="$(_mb_parse "$user")"
    if [ -n "$parsed" ] && [ "$parsed" -ge 256 ]; then
      MB_OCR_OVERRIDDEN=0
      MB_OCR_FIXED=1
      MB_OCR="$parsed"
    fi
  fi
  maxw=1
  [ $((pool - MB_OCR - 4096)) -ge 0 ] && maxw=$((1 + (pool - MB_OCR - 4096) / MB_OCR))
  MB_OCR_AUTO=0
  want="${SHERPA_OCR_WORKERS:-1}"
  if [ "$(_mb_norm "$want")" = auto ]; then
    MB_OCR_AUTO=1; want="$maxw"
  fi
  case "$want" in ""|*[!0-9]*) want=1 ;; esac
  [ "$want" -lt 1 ] && want=1
  MB_OCR_WORKERS_WANTED="$want"
  MB_OCR_WORKERS="$want"
  [ "$MB_OCR_WORKERS" -gt "$maxw" ] && MB_OCR_WORKERS="$maxw"
  MB_OCR_WORKERS_MEM="$MB_OCR_WORKERS"
  mem_budget_cpu_total
  mem_budget_compute_cpu
  [ "$MB_OCR_AUTO" = 1 ] && MB_OCR_WORKERS_WANTED="$MB_OCR_WORKERS"
  # Neo4j の設定値は LibreOffice・OCR を決めた後に反映する（他の部品の割り振りは自動のまま。足りない分は残りの警告で知らせる）
  MB_NEO_NOTE=""; MB_NEO_HEAP_FIXED=0; MB_NEO_PC_FIXED=0; MB_NEO_TX_FIXED=0
  if [ -n "${SHERPA_NEO4J_HEAP_FIXED:-}" ] && _mb_setting SHERPA_NEO4J_HEAP_FIXED "$SHERPA_NEO4J_HEAP_FIXED" 512; then
    MB_NEO_HEAP="$MB_PARSED"; MB_NEO_HEAP_FIXED=1
  fi
  if [ -n "${SHERPA_NEO4J_PAGECACHE_FIXED:-}" ] && _mb_setting SHERPA_NEO4J_PAGECACHE_FIXED "$SHERPA_NEO4J_PAGECACHE_FIXED" 256; then
    MB_NEO_PC="$MB_PARSED"; MB_NEO_PC_FIXED=1
  fi
  MB_NEO_TX=$((MB_NEO_HEAP * 70 / 100))
  if [ "${SHERPA_NEO4J_TX_MEMORY_MAX:-}" = "0" ]; then
    MB_NEO_TX=0; MB_NEO_TX_FIXED=1
  elif [ -n "${SHERPA_NEO4J_TX_MEMORY_MAX:-}" ] && _mb_setting SHERPA_NEO4J_TX_MEMORY_MAX "$SHERPA_NEO4J_TX_MEMORY_MAX" 10; then
    MB_NEO_TX="$MB_PARSED"; MB_NEO_TX_FIXED=1
  fi
  MB_REST=$((m - MB_OS - MB_ES_LIMIT - MB_NEO_HEAP - MB_NEO_PC - MB_LO - MB_OCR * MB_OCR_WORKERS))
  [ "$MB_REST" -lt 0 ] && MB_REST=0
  mem_budget_compute_lo
  return 0
}

# LibreOffice の本数 MB_LO_WORKERS と 1 回に渡す原本の合計 MB_LO_BATCH（MB）を決める（mem_budget_compute から呼ぶ）。
mem_budget_compute_lo() {
  local want left
  want="$(_mb_range "${SHERPA_LEGACY_WORKERS:-}" 0 8)"
  [ -z "$want" ] && want="$(_mb_range "${SHERPA_MD_WORKERS:-}" 1 8)"
  [ -z "$want" ] && want=4
  [ "$want" -lt 1 ] && want=1
  MB_LO_WORKERS=1
  left="$MB_REST"
  while [ "$MB_LO" -gt 0 ] && [ "$MB_LO_WORKERS" -lt "$want" ] && [ $((left - MB_LO)) -ge 4096 ]; do
    MB_LO_WORKERS=$((MB_LO_WORKERS + 1))
    left=$((left - MB_LO))
  done
  MB_LO_BATCH=64
  return 0
}

# 全体のメモリ（MB）を決める: ホストと Docker の小さい方。どちらも取れなければ 8192。
# MB_HOST / MB_DOCKER / MB_TOTAL_SOURCE も入れる。
mem_budget_detect() {
  local info bytes cpus
  MB_HOST="$(mem_budget_host_mb)"
  MB_HOST_CPUS="$(mem_budget_host_cpus)"
  info="$(mem_budget_docker_info)"
  bytes="" cpus=""
  read -r bytes cpus <<< "$info" || true
  MB_DOCKER=""; MB_DOCKER_CPUS=""
  case "$bytes" in ""|*[!0-9]*) ;; *) MB_DOCKER=$((bytes / 1048576)) ;; esac
  case "$cpus" in ""|*[!0-9]*) ;; *) MB_DOCKER_CPUS="$cpus" ;; esac
  MB_TOTAL_SOURCE=host
  local t="${MB_HOST:-}"
  if [ -n "$MB_DOCKER" ] && { [ -z "$t" ] || [ "$MB_DOCKER" -lt "$t" ]; }; then
    t="$MB_DOCKER"; MB_TOTAL_SOURCE=docker
  fi
  if [ -z "$t" ]; then t=8192; MB_TOTAL_SOURCE=default; fi
  MB_TOTAL_DETECTED="$t"
}

mem_budget_line() {
  awk -v mode="${1:-}" -v t="$MB_TOTAL" -v os="$MB_OS" -v esh="$MB_ES_HEAP" -v esl="$MB_ES_LIMIT" \
      -v nh="$MB_NEO_HEAP" -v np="$MB_NEO_PC" -v tx="$MB_NEO_TX" -v nf="$MB_NEO_HEAP_FIXED$MB_NEO_PC_FIXED$MB_NEO_TX_FIXED" -v note="$MB_NEO_NOTE" \
      -v lo="$MB_LO" -v lw="$MB_LO_WORKERS" -v lb="$MB_LO_BATCH" -v ocr="$MB_OCR" -v rest="$MB_REST" -v ov="$MB_OCR_OVERRIDDEN" \
      -v of="$MB_OCR_FIXED" -v basis="$MB_OCR_BASIS" -v w="$MB_OCR_WORKERS" -v wm="$MB_OCR_WORKERS_MEM" -v ww="$MB_OCR_WORKERS_WANTED" -v au="${MB_OCR_AUTO:-0}" 'BEGIN{
    nfx = (nf != "000" ? "（設定値あり）" : "")
    ig = (note != "" ? "。読めないため無視した設定: " note "（4g・4096m のように単位を付けてください）" : "")
    txs = (tx == 0 ? "無制限" : sprintf("%.1f", tx/1024))
    tag = (ov ? "（設定値で絞った）" : (of ? "（指定値）" : (basis == "model_small" ? "（軽い設定）" : "")))
    cnt = (au ? sprintf("×%d本（自動）", w) : ((w > 1 || ww > 1) ? sprintf("×%d本", w) : ""))
    cut = (ww > wm ? sprintf("。OCR は %d本の希望をメモリが足りないため %d本に減らしました", ww, wm) : "")
    if (wm > w && !au) cut = cut sprintf("。OCR は %d本を CPU が足りないため %d本に減らしました", wm, w)
    low = (rest < 4096 ? "。残りが少ないため、メモリを増やすか OCR を止めてください" : "")
    lwn = (lw > 1 ? sprintf("×%d本", lw) : "")
    lws = (lw > 1 ? sprintf("うち LibreOffice の 2 本目から %.1f。", lo * (lw - 1) / 1024) : "")
    if (mode == "--warnings") {
      if (cut low ig != "") print "注意: " substr(cut low ig, length("。") + 1)
      exit
    }
    printf "メモリの割り振り: 全体 %.1fGB・OS %.1f・ES ヒープ %.2f（上限 %.2f）・Neo4j ヒープ %.1f＋キャッシュ %.1f・書き込み上限 %s%s・LibreOffice %.1f%s（1 回に渡す原本 %dMB まで）・OCR 上限 %.1f%s%s・残り %.1fGB（%sWeb・取り込みワーカー・LibreOffice・PostgreSQL の目安）%s%s%s\n",
      t/1024, os/1024, esh/1024, esl/1024, nh/1024, np/1024, txs, nfx, lo/1024, lwn, lb, ocr/1024, tag, cnt, rest/1024, lws, cut, low, ig }'
}

# OCR の CPU の割り振りを 1 行で。CPU の数が取れないときは割り振らない旨を出す。
mem_budget_cpu_line() {
  if [ -z "${MB_CPU_TOTAL:-}" ]; then
    echo "CPUの割り振り: CPU の数が取れないため割り振りません（OCR は SHERPA_OCR_CPUS・SHERPA_OCR_THREADS に書いた値だけを使います）"
    return 0
  fi
  awk -v mode="${1:-}" -v c="$MB_CPU_TOTAL" -v cpus="${MB_OCR_CPUS:-}" -v th="${MB_OCR_THREADS:-}" -v w="$MB_OCR_WORKERS" -v wm="$MB_OCR_WORKERS_MEM" \
      -v note="$MB_CPU_NOTE" -v au="${MB_OCR_AUTO:-0}" 'BEGIN{
    used = cpus * w
    left = c - used; if (left < 0) left = 0
    cut = (wm > w && !au ? sprintf("。OCR は %d本を CPU が足りないため %d本に減らしました", wm, w) : "")
    ig = (note != "" ? "。" note : "")
    if (mode == "--warnings") {
      if (ig != "") print "注意: " note
      exit
    }
    printf "CPUの割り振り: 全体 %d個・OCR 1本あたり 上限 %d個・スレッド %d×%d本・他に残す %d個%s%s\n", c, cpus, th, w, left, cut, ig }'
}

# 機械と Docker のメモリ・CPU を並べ、Docker 側が機械より明らかに小さいときだけ警告と上げ方を足す
# （メモリが機械の 3/4 未満、または CPU が機械より少ない）。どちらも取れていないときは何も出さない。
# Linux に直接入れた Docker は機械と同じ値になるので警告は出ない。割り振りの計算は変えない。
mem_budget_resources() {
  [ -n "${MB_HOST:-}" ] || [ -n "${MB_DOCKER:-}" ] || return 0
  awk -v mode="${1:-}" -v hm="${MB_HOST:-}" -v hc="${MB_HOST_CPUS:-}" -v dm="${MB_DOCKER:-}" -v dc="${MB_DOCKER_CPUS:-}" 'BEGIN{
    hs = (hm != "" ? sprintf("メモリ %.1fGB", hm/1024) : "メモリ 不明")
    hs = hs (hc != "" ? sprintf("・CPU %d 個", hc) : "")
    ds = (dm != "" ? sprintf("メモリ %.1fGB", dm/1024) : "メモリ 不明")
    ds = ds (dc != "" ? sprintf("・CPU %d 個", dc) : "")
    if (dm == "" && dc == "") ds = "取得できませんでした"
    small_mem = (hm != "" && dm != "" && dm * 4 < hm * 3)
    small_cpu = (hc != "" && dc != "" && dc + 0 < hc + 0)
    if (mode != "--warnings" || small_mem || small_cpu || dm == "") printf "機械: %s ／ Docker に割り当てられた分: %s\n", hs, ds
    if (small_mem || small_cpu) {
      what = (small_mem && small_cpu ? "メモリも CPU も" : (small_mem ? "メモリ" : "CPU"))
      printf "注意: Docker に割り当てられた%sが機械より小さいため、OCR などはその範囲でしか動けません。\n", what
      printf "      上げ方: Docker Desktop は Settings → Resources、WSL2 は .wslconfig の memory=・processors= を増やして Docker を再起動してください。\n"
    }
  }'
}

mem_budget_json() {
  printf '{"total_mb":%s,"host_mb":%s,"docker_mb":%s,"total_source":"%s","os_mb":%s,"es_heap_mb":%s,"es_limit_mb":%s,"neo4j_heap_mb":%s,"neo4j_pagecache_mb":%s,"neo4j_tx_memory_mb":%s,"libreoffice_mb":%s,"libreoffice_bytes":%s,"libreoffice_workers":%s,"libreoffice_batch_mb":%s,"ocr_limit_mb":%s,"ocr_limit_basis":"%s","ocr_overridden":%s,"ocr_fixed":%s,"ocr_workers":%s,"ocr_workers_wanted":%s,"ocr_workers_auto":%s,"rest_mb":%s,"host_cpus":%s,"docker_cpus":%s,"cpu_total":%s,"ocr_cpus":%s,"ocr_threads":%s,"ocr_workers_by_memory":%s}\n' \
    "$MB_TOTAL" "${MB_HOST:-null}" "${MB_DOCKER:-null}" "${MB_TOTAL_SOURCE:-host}" "$MB_OS" "$MB_ES_HEAP" "$MB_ES_LIMIT" \
    "$MB_NEO_HEAP" "$MB_NEO_PC" "$MB_NEO_TX" "$MB_LO" "$((MB_LO * 1048576))" "$MB_LO_WORKERS" "$MB_LO_BATCH" "$MB_OCR" "$MB_OCR_BASIS" "$([ "$MB_OCR_OVERRIDDEN" = 1 ] && echo true || echo false)" \
    "$([ "$MB_OCR_FIXED" = 1 ] && echo true || echo false)" "$MB_OCR_WORKERS" "$MB_OCR_WORKERS_WANTED" "$([ "${MB_OCR_AUTO:-0}" = 1 ] && echo true || echo false)" "$MB_REST" "${MB_HOST_CPUS:-null}" "${MB_DOCKER_CPUS:-null}" \
    "${MB_CPU_TOTAL:-null}" "${MB_OCR_CPUS:-null}" "${MB_OCR_THREADS:-null}" "$MB_OCR_WORKERS_MEM"
}

# compose が受ける変数。OCR は設定値で絞っていないとき計算値（指定値ならその値）を入れる（古い .env の大きい値で残りを食わせない）。
# SHERPA_OCR_WORKERS_RESOLVED は scripts/ocr/ocr-up.sh が `--scale ocr-worker=N` に使う。
# SHERPA_OCR_CPUS_RESOLVED（compose の cpus）・SHERPA_OCR_THREADS_RESOLVED（ワーカーの SHERPA_OCR_THREADS）は CPU の数が取れたときだけ入れる。
mem_budget_env() {
  echo "export SHERPA_ES_HEAP_RESOLVED=${MB_ES_HEAP}m"
  echo "export SHERPA_ES_MEM_LIMIT_RESOLVED=${MB_ES_LIMIT}m"
  echo "export SHERPA_NEO4J_HEAP_RESOLVED=${MB_NEO_HEAP}m"
  echo "export SHERPA_NEO4J_PAGECACHE_RESOLVED=${MB_NEO_PC}m"
  echo "export SHERPA_NEO4J_TX_MEMORY_RESOLVED=$([ "$MB_NEO_TX" = 0 ] && echo 0 || echo "${MB_NEO_TX}m")"
  [ "$MB_OCR_OVERRIDDEN" = 1 ] || echo "export SHERPA_OCR_MEMORY_LIMIT=${MB_OCR}m"
  echo "export SHERPA_OCR_WORKERS_RESOLVED=${MB_OCR_WORKERS}"
  [ -n "${MB_OCR_CPUS:-}" ] && echo "export SHERPA_OCR_CPUS_RESOLVED=${MB_OCR_CPUS}"
  [ -n "${MB_OCR_THREADS:-}" ] && echo "export SHERPA_OCR_THREADS_RESOLVED=${MB_OCR_THREADS}"
  return 0
}

# 割り振り済み（SHERPA_NEO4J_HEAP_RESOLVED がある）で 1 回の書き込みの上限だけが無いとき、明示の値かヒープの 7 割を export する。
# 守ること: 上限を compose の既定値（小さい固定値）に落とさない。
mem_budget_fill_tx_from_resolved_heap() {
  local heap
  [ -n "${SHERPA_NEO4J_TX_MEMORY_RESOLVED:-}" ] && return 0
  if [ "${SHERPA_NEO4J_TX_MEMORY_MAX:-}" = "0" ]; then
    export SHERPA_NEO4J_TX_MEMORY_RESOLVED=0
    return 0
  fi
  if [ -n "${SHERPA_NEO4J_TX_MEMORY_MAX:-}" ] && _mb_setting SHERPA_NEO4J_TX_MEMORY_MAX "$SHERPA_NEO4J_TX_MEMORY_MAX" 10; then
    export SHERPA_NEO4J_TX_MEMORY_RESOLVED="${MB_PARSED}m"
    return 0
  fi
  heap="$(_mb_parse "$SHERPA_NEO4J_HEAP_RESOLVED")"
  [ -n "$heap" ] && export SHERPA_NEO4J_TX_MEMORY_RESOLVED="$((heap * 70 / 100))m"
  return 0
}

# 検出 → 計算 → compose 用の変数を export する。既に割り振り済み（変数がある）なら何もしない。
mem_budget_apply() {  # $1=全体 MB（省略時は検出）
  if [ -n "${SHERPA_NEO4J_HEAP_RESOLVED:-}" ]; then
    mem_budget_fill_tx_from_resolved_heap
    return 0
  fi
  if [ -n "${1:-}" ]; then
    MB_HOST=""; MB_DOCKER=""; MB_HOST_CPUS=""; MB_DOCKER_CPUS=""; MB_TOTAL_SOURCE=given; MB_TOTAL_DETECTED="$1"
  else
    mem_budget_detect
  fi
  mem_budget_compute "$MB_TOTAL_DETECTED"
  eval "$(mem_budget_env)"
}

# 結果を RUN_DIR などの JSON に書く（取り込みワーカーなど他の部品が同じ規則を読む）。
mem_budget_write_json() {  # $1=書き出し先
  local dest="$1" tmp
  mkdir -p "$(dirname "$dest")"
  tmp="$dest.tmp.$$"
  mem_budget_json > "$tmp" && mv -f "$tmp" "$dest"
}

if [ -z "${_MB_CLI:-}" ] && [ "${BASH_SOURCE[0]}" = "$0" ]; then
  set -euo pipefail
  _MB_CLI=1
  mode=line total=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --total-mb) total="${2:?--total-mb に MB を指定してください}"; shift 2 ;;
      --cpus) MB_CPUS_GIVEN="${2:?--cpus に CPU の数を指定してください}"; shift 2 ;;
      --env|--line|--json) mode="${1#--}"; shift ;;
      *) echo "usage: $0 [--total-mb N] [--cpus N] [--env|--line|--json]" >&2; exit 2 ;;
    esac
  done
  ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
  # shellcheck source=scripts/lib/run-common.sh
  . "$ROOT/scripts/lib/run-common.sh"
  mem_budget_load_env
  if [ -n "$total" ]; then
    MB_HOST=""; MB_DOCKER=""; MB_HOST_CPUS=""; MB_DOCKER_CPUS=""; MB_TOTAL_SOURCE=given
  else
    mem_budget_detect; total="$MB_TOTAL_DETECTED"
  fi
  mem_budget_compute "$total"
  case "$mode" in
    env) mem_budget_env ;;
    json) mem_budget_json ;;
    *) mem_budget_line; mem_budget_cpu_line; mem_budget_resources ;;
  esac
fi
