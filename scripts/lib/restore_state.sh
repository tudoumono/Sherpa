#!/usr/bin/env bash
# 復元の途中の印と、印がある間の起動の拒否（source 専用・bash 3.2 で動く書き方）。
# 使う側: scripts/restore.sh（印を置く・消す）／scripts/start.sh・scripts/run-*.sh・sherpa_compose（起動前の拒否）。
#
# 印は箱の名前ごとに 1 つ: <RUN_DIR>/restore-in-progress.<箱の名前>（個人領域・派生物・箱の外）。
# 中身は KEY=VALUE（backup=控えの場所・manifest_sha256=控えの MANIFEST の sha256・started=始めた時刻）。
# 呼び出し側が run-common.sh を読んでから使う（RUN_DIR・sherpa_project）。

restore_marker_file() {  # $1=箱の名前
  printf '%s\n' "$RUN_DIR/restore-in-progress.$1"
}

restore_marker_get() {  # $1=印のファイル $2=キー
  [ -f "$1" ] || return 0
  grep -m1 "^$2=" "$1" 2>/dev/null | cut -d= -f2- || true
}

# 起動に使う箱の名前の印を 1 行ずつ出す。名前を決められないときは、全部の箱の印を出す。
restore_markers_for_startup() {
  local name f
  name="$(sherpa_project >/dev/null 2>&1; printf '%s' "${SHERPA_PROJECT:-}")"
  if [ -n "$name" ]; then
    f="$(restore_marker_file "$name")"
    if [ -e "$f" ]; then printf '%s\n' "$f"; fi
    return 0
  fi
  for f in "$RUN_DIR"/restore-in-progress.*; do
    if [ -e "$f" ]; then printf '%s\n' "$f"; fi
  done
}

# 起動してよい状態かを確かめる。復元の途中の印があれば、理由と直し方を標準エラーへ出して 1 を返す。
restore_guard() {
  local markers f src
  markers="$(restore_markers_for_startup)"
  [ -n "$markers" ] || return 0
  while IFS= read -r f; do
    src="$(restore_marker_get "$f" backup)"
    cat >&2 <<EOF
✗ 復元が途中で止まっています（箱: ${f##*/restore-in-progress.}）。この状態では起動できません。
  同じ控えでもう一度復元してください: make restore FROM=${src:-<止まったときの控え>}
  （印: ${f}）
EOF
  done <<<"$markers"
  return 1
}
