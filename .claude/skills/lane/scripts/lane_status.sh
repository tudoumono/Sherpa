#!/usr/bin/env bash
# 並列レーン開発の収束表を出す。`git worktree list --porcelain` を読み取り専用で走査し、
# main 本体と `tmp/worktrees/rv-*`（RV 用の切り離し worktree）を除く各 worktree について
# 1行のレーン状態を出す。最終ゲート結果は追わない（メインが `make gate-slice` を自分で
# 実行した出力を別途貼る・docs/20-開発ハーネス.md §5・.claude/skills/lane/SKILL.md ④）。
# 使い方: lane_status.sh [統合の枝]（既定 main）
set -u

TRUNK="${1:-main}"
TRUNK_REF="refs/heads/$TRUNK"     # 同じ名前のタグを枝と取り違えない
if ! git show-ref --verify -q "$TRUNK_REF"; then
  echo "${TRUNK} ブランチが解決できません" >&2
  exit 1
fi

echo "| レーン(ブランチ) | パス | 基点=${TRUNK}? | ahead/behind ${TRUNK} | 変更ファイル数 | 未コミット件数 | 状態 |"
echo "|---|---|---|---|---|---|---|"

# `merge-tree --write-tree` は名前どおり、実際にマージ結果のツリーオブジェクトを本体の
# オブジェクトストアへ書き込む（git の仕様）。冒頭のコメントが謳う「読み取り専用」を守るため、
# 書き込み先を使い捨ての一時ディレクトリへ逃がし（GIT_OBJECT_DIRECTORY）、読み取りは本体の
# オブジェクトストア（GIT_ALTERNATE_OBJECT_DIRECTORIES）へフォールバックさせる。
# mktemp 失敗時は判定不能につき「衝突」扱い（⑥の人手確認へ寄せる＝安全側）。
_merge_tree_no_conflict() {
  local path="$1" tmp_objdir common_dir rc
  tmp_objdir="$(mktemp -d)" || return 1
  common_dir="$(git -C "$path" rev-parse --git-common-dir 2>/dev/null)"
  case "$common_dir" in
    /*|"") ;;
    *) common_dir="$path/$common_dir" ;;
  esac
  GIT_OBJECT_DIRECTORY="$tmp_objdir" GIT_ALTERNATE_OBJECT_DIRECTORIES="${common_dir}/objects" \
    git -C "$path" merge-tree --write-tree "$TRUNK_REF" HEAD >/dev/null 2>&1
  rc=$?
  rm -rf "$tmp_objdir"
  return $rc
}

# porcelain 出力はレコードを空行で区切る。1レコードずつ読み、path/branch を抽出する。
worktree=""
branch=""
is_first_record=1

_emit() {
  local path="$1" branch="$2"
  [ -z "$path" ] && return 0
  case "$path" in
    */tmp/worktrees/rv-*) return 0 ;;
  esac

  local lane_label="${branch:-detached}"

  # `<統合の枝>...HEAD`（triple-dot）は内部で merge-base を求めた上での対称差分なので、
  # 左側の behind は「merge-base から統合の枝までのコミット数」＝旧実装が別呼び出しで求めていた
  # 値と同一。merge-base を別途呼ばず、この1回の rev-list から baseline 状態も導く（重複計算の除去）。
  local lr behind ahead status_baseline baseline_stale
  lr="$(git -C "$path" rev-list --left-right --count "$TRUNK_REF...HEAD" 2>/dev/null)"
  behind="$(echo "$lr" | awk '{print $1}')"
  ahead="$(echo "$lr" | awk '{print $2}')"
  [ -z "$behind" ] && behind="?"
  [ -z "$ahead" ] && ahead="?"
  local ahead_behind="+${ahead}/-${behind}"

  if [ "$behind" = "?" ]; then
    status_baseline="不明"
    baseline_stale=1
  elif [ "$behind" = "0" ]; then
    status_baseline="ok"
    baseline_stale=0
  else
    status_baseline="behind ${behind}"
    baseline_stale=1
  fi

  local changed_files
  changed_files="$(git -C "$path" diff --name-only "$TRUNK_REF...HEAD" 2>/dev/null | wc -l | tr -d ' ')"

  local uncommitted
  uncommitted="$(git -C "$path" status --porcelain 2>/dev/null | wc -l | tr -d ' ')"

  local state
  if [ "${uncommitted:-0}" -gt 0 ]; then
    state="作業中"
  elif [ "${ahead:-0}" = "0" ]; then
    state="空"
  elif [ "$baseline_stale" = "1" ]; then
    state="要rebase"
  elif _merge_tree_no_conflict "$path"; then
    state="ゲート待ち"
  else
    state="衝突"
  fi

  echo "| ${lane_label} | ${path} | ${status_baseline} | ${ahead_behind} | ${changed_files} | ${uncommitted} | ${state} |"
}

while IFS= read -r line; do
  if [ -z "$line" ]; then
    if [ "$is_first_record" = 1 ]; then
      is_first_record=0
    else
      _emit "$worktree" "$branch"
    fi
    worktree=""
    branch=""
    continue
  fi
  case "$line" in
    "worktree "*) worktree="${line#worktree }" ;;
    "branch "*) branch="${line#branch refs/heads/}" ;;
  esac
# porcelain 出力の末尾には空行が無いため、`echo` で仕上げの空行を足して最後のレコードも
# 上のループ内の空行分岐で拾わせる（ループ外に別処理を持たない一本化）。
done < <(git worktree list --porcelain; echo)
