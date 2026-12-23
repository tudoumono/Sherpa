#!/usr/bin/env bash
# 復元の前に、控えを展開した後の大きさと置き場ごとの空きを比べる部品（source 専用・bash 3.2・bsdtar／GNU tar の両方で動く）。
# 使う側: scripts/restore.sh（大きさ・空きを求める）／scripts/backup.sh（控えに大きさを書く）。大きさの単位はすべて KiB。

# 置き場ごとに残しておく余裕（KiB）。
RESTORE_SPACE_MARGIN_KB=524288

# 置き場の空きと装置の名前を「空き<TAB>装置」で出す。まだ無い置き場は、いちばん近い実在する親で測る。分からなければ 1。
restore_space_host() {  # $1=置き場
  local p="$1" line
  while [ ! -e "$p" ]; do p="$(dirname "$p")"; done
  line="$(df -Pk "$p" 2>/dev/null | awk 'NR==2 {print $4 "\t" $1}')" || return 1
  case "$line" in [0-9]*"	"?*) printf '%s\n' "$line" ;; *) return 1 ;; esac
}

# Docker の箱の置き場の空きを「空き<TAB>装置」で出す（使い捨ての無名の箱を作業用のコンテナに付けて測る）。分からなければ 1。
# 呼び出し側の _docker と IMAGE を使う。
restore_space_docker() {
  local line
  line="$(_docker run --rm --entrypoint df -v /sherpa-space "$IMAGE" -Pk /sherpa-space 2>/dev/null \
    | awk 'NR==2 {print $4 "\t" $1}')" || return 1
  case "$line" in [0-9]*"	"?*) printf '%s\n' "$line" ;; *) return 1 ;; esac
}

# 箱の中身の大きさ（du）を出す。分からなければ 1。呼び出し側の _docker と IMAGE を使う。
restore_volume_kb() {  # $1=箱の名前
  local kb
  kb="$(_docker run --rm --entrypoint du -v "$1:/v:ro" "$IMAGE" -sk /v 2>/dev/null | awk 'NR==1 {print $1}')" || return 1
  case "$kb" in ''|*[!0-9]*) return 1 ;; esac
  printf '%s\n' "$kb"
}

# 置き場の中身の大きさ（du）を出す。無い・分からなければ 1。
restore_dir_kb() {  # $1=置き場
  local kb
  [ -d "$1" ] || return 1
  kb="$(du -sk "$1" 2>/dev/null | awk 'NR==1 {print $1}')" || return 1
  case "$kb" in ''|*[!0-9]*) return 1 ;; esac
  printf '%s\n' "$kb"
}

# 箱を 1 つずつ「消す → 作る → 展開する」ときに、途中で要るいちばん大きい空きを出す。
# 引数は「新しい大きさ 消える大きさ」の組を順に並べたもの。
restore_peak_kb() {
  local cum=0 peak=0
  while [ $# -ge 2 ]; do
    cum=$(( cum + $1 - $2 ))
    [ "$cum" -gt "$peak" ] && peak="$cum"
    shift 2
  done
  printf '%s\n' "$peak"
}

# 「表示名<TAB>要る KiB<TAB>空き KiB（空なら不明）<TAB>装置」の行を標準入力から読み、同じ装置の分は合わせて比べる。
# 表を標準出力へ出し、足りない置き場があれば 1、空きの分からない置き場があれば 2（足りないが優先）、全部足りれば 0。
restore_space_compare() {
  awk -F '\t' -v margin="$RESTORE_SPACE_MARGIN_KB" '
    function human(k) { return (k >= 1048576) ? sprintf("%.1f GiB", k / 1048576) : sprintf("%.0f MiB", k / 1024) }
    {
      if ($3 == "") { unknown = unknown sprintf("  %s: 要る %s ／ 空きは分かりません\n", $1, human($2)); nunk++; next }
      key = $4
      if (!(key in need)) { order[++n] = key; label[key] = $1 } else { label[key] = label[key] "・" $1 }
      need[key] += $2; avail[key] = $3
    }
    END {
      for (i = 1; i <= n; i++) {
        k = order[i]; want = need[k] + margin
        mark = (want > avail[k]) ? "  ← 足りません" : ""
        if (want > avail[k]) short = 1
        printf "  %s（%s）: 要る %s（余裕 %s を含む） ／ 空き %s%s\n", label[k], k, human(want), human(margin), human(avail[k]), mark
      }
      printf "%s", unknown
      exit short ? 1 : (nunk ? 2 : 0)
    }'
}

# プラグインの配置先は本体と同じく絶対パスで、親を含めリンクを辿らない。
chat_extensions_dir() {
  local value dir kb
  value="$(sherpa_effective_env SHERPA_CHAT_EXTENSIONS_DIR)" || {
    fail "SHERPA_CHAT_EXTENSIONS_DIR を読み取れません。"; return 1
  }
  dir="$("${PYTHON_BIN:-python3}" "$ROOT/scripts/lib/backup_archive.py" --plugins-dir "${value:-$(pwd -P)/chat-extensions}")" || return 1
  dir="$(abspath "$dir")" || return 1
  kb="$(effective_dir SHERPA_KB_DIR data/kb)" || return 1
  if sherpa_path_within "$ROOT" "$dir"; then
    fail "プラグインの配置先が広すぎます: $dir"; return 1
  fi
  set -- "$USERS" "$DERIVED" "$(abspath "$RUN_DIR")" "$(abspath "$(sherpa_dotenv_file)")" "$kb" "$1"
  check_plugin_overlap "$dir" "$@" || return 1
  printf '%s\n' "$dir"
}

check_plugin_overlap() {
  local dir="$1" other
  shift
  "${PYTHON_BIN:-python3}" "$ROOT/scripts/lib/backup_archive.py" --check-overlap "$dir" "$@" || return 1
  for other in "$@"; do
    if sherpa_paths_overlap "$dir" "$other"; then
      fail "プラグインの配置先が他の置き場と重なっています: $dir / $other"; return 1
    fi
  done
}
