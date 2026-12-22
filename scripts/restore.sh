#!/usr/bin/env bash
# make backup で取ったバックアップからストア・個人領域を戻す。
#
#   make restore FROM=data/backups/20260818-103000        # 内容を表示 → 箱が既にあれば箱の名前、無ければ `yes` を打つ
#   make restore FROM=... YES=1                            # 箱がまだ無い環境へ、確認せず実行（スクリプト用）
#   make restore FROM=... YES=1 REPLACE=<箱の名前>          # 既にある箱を置き換える（スクリプト用）
#
# 手順:
#   1. MANIFEST の sha256 を照合（1つでも合わなければ何もせず止まる）
#   2. アプリ/ストア停止中を要求（動いていれば止めない・make stop を案内）。展開した後の大きさと置き場ごとの空きを比べ、
#      足りなければ何も変えずに止まる。最初に消す前に「復元の途中」の印を置き、全部済んだら消す（印がある間は起動を断る）
#      既にある箱は、名前を打つか REPLACE=<名前> のときだけ消す。複製（同じ機械・別の名前）では元の置き場を使わせない
#   3. 各ボリューム: docker volume rm → create → tar 展開（3つすべてを照合）
#   4. 個人領域: 今のディレクトリを <dir>.before-restore-<日時> へ退避してから展開
#      （派生物 derived.tar.gz があれば同様）
#   5. env は**上書きしない**（今の .env と差分があればキー名だけ表示・接続先や鍵は手で判断する）
#
# ボリュームは消して作り直す（上書き展開だと消えたはずのファイルが残って壊れる）。今の内容を残したい
# なら、復元の**前に** make backup でもう1つ取っておく（この script は退避しない・案内するだけ）。
set -Eeuo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

# shellcheck source=scripts/lib/run-common.sh
. "$ROOT/scripts/lib/run-common.sh"
# shellcheck source=scripts/lib/restore_space.sh
. "$ROOT/scripts/lib/restore_space.sh"
# shellcheck source=scripts/lib/restore_state.sh
. "$ROOT/scripts/lib/restore_state.sh"
sherpa_env_default SHERPA_COMPOSE_PROJECT COMPOSE_PROJECT_NAME

note()  { echo "・ $*"; }
ok()    { echo "OK: $*"; }
warn()  { echo "ⓘ  $*" >&2; }
fail()  { echo "✗ $*" >&2; }

usage() {
  cat <<'EOF'
使い方: scripts/restore.sh <backup_dir>   （YES=1 で確認省略。既にある箱を置き換えるときは REPLACE=<箱の名前> も要る）
  --check は控えの検査だけを行い、復元先を変更しません。
  <backup_dir> は make backup が作った data/backups/<日時>/（MANIFEST を含む）
環境変数: COMPOSE_PROJECT_NAME（復元先の箱の名前。起動と同じく、無ければ docker-compose.yml の name）
          SHERPA_COMPOSE_PROJECT（書くなら COMPOSE_PROJECT_NAME と同じ値。食い違えば何もせずに止まる）
          REPLACE（既にある箱を置き換えるときの箱の名前。復元先と一致しなければ止まる）
          前の復元が途中で止まっているときは、同じ控えならそのままやり直せる。違う控えは箱の名前の打ち込みが要る（YES=1 では進まない）
          ALLOW_SAME_PLACE（別の機械からの複製で、元の置き場と同じ場所を使ってよいと確かめた置き場の絶対パス。改行区切り）
          SHERPA_USERS_DIR / SHERPA_DERIVED_DIR（既定は .env → data/users, data/derived）
EOF
}

YES="${YES:-0}"
REPLACE="${REPLACE:-}"
CHECK_ONLY=0
SRC=""
while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --check) CHECK_ONLY=1 ;;
    --yes) YES=1 ;;
    -*) fail "不明な引数: $1"; usage >&2; exit 2 ;;
    *) [ -z "$SRC" ] || { fail "引数が多すぎます"; usage >&2; exit 2; }; SRC="$1" ;;
  esac
  shift
done
[ -n "$SRC" ] || { usage >&2; exit 2; }

abspath() {
  local path resolved
  case "$1" in /*) path="$1" ;; *) path="$ROOT/${1#./}" ;; esac
  if ! resolved="$(sherpa_resolve_real_path "$path")"; then
    fail "パスを正規化できません（realpath / ${PYTHON_BIN:-python3} のどちらも使えません）: $path"
    exit 1
  fi
  printf '%s\n' "$resolved"
}
path_contains() {  # $1 が $2 と同じ、またはその祖先（同じ実体も含む）
  sherpa_path_within "$2" "$1"
}
paths_overlap() { sherpa_paths_overlap "$1" "$2"; }
effective_dir() {  # $1=変数名 $2=既定。起動と同じ読み方で決めた実効の置き場（絶対パス）
  local v
  if ! v="$(sherpa_effective_env "$1")"; then
    fail "設定ファイルを起動と同じ読み方で読めないため、$1 の実効の値を決められません（どこかで未定義の変数を参照しているなど）: $(sherpa_dotenv_file)"
    return 1
  fi
  abspath "${v:-$2}"
}

if [ "$CHECK_ONLY" = 0 ]; then
# 置き場の実効の値は、台本の中の変数を代入する前に決める（起動時と同じ環境で読むため）
USERS="$(effective_dir SHERPA_USERS_DIR data/users)" || { fail "復元を中止します（何も変更していません）。"; exit 1; }
DERIVED="$(effective_dir SHERPA_DERIVED_DIR data/derived)" || { fail "復元を中止します（何も変更していません）。"; exit 1; }
fi
SRC="$(abspath "$SRC")"
MANIFEST="$SRC/MANIFEST"
[ -d "$SRC" ] || { fail "バックアップディレクトリがありません: $SRC"; exit 1; }
[ -f "$MANIFEST" ] || { fail "MANIFEST がありません（make backup で作ったディレクトリを指定してください）: $SRC"; exit 1; }
[ ! -L "$MANIFEST" ] || { fail "MANIFEST は symlink を受け付けません: $MANIFEST"; exit 1; }
grep -qx 'sherpa_backup=1' "$MANIFEST" || { fail "MANIFEST の形式が違います: $MANIFEST"; exit 1; }

manifest_get() { grep -E "^$1=" "$MANIFEST" | head -1 | cut -d= -f2- || true; }

SRC_PROJECT="$(manifest_get project)"
[[ "$SRC_PROJECT" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || {
  fail "MANIFEST の project 名が不正です: $SRC_PROJECT"; exit 1;
}
[ "$(manifest_get complete)" = 1 ] || {
  fail "バックアップに完成印 complete=1 がありません（取得途中のディレクトリの疑い）: $SRC"; exit 1;
}
# --- 1. sha256 照合（何かを消す前に必ず） ---------------------------------------
note "MANIFEST の sha256 を照合中..."
if [ ! -d "$SRC/volumes" ] || [ -L "$SRC/volumes" ]; then
  fail "PostgreSQL・Neo4j・Elasticsearch の volumes フォルダを確認できません。"
  exit 1
fi
# 連想配列（bash 4+）は使わない（macOS 標準の bash は 3.2）。空白区切りの文字列＋case 照合で代用する。
# 許可名に空白は含まれないため、空白を含む rel は一致せず拒否される＝fail-closed のままで安全性は変わらない。
ALLOWED_LIST="env users.tar.gz derived.tar.gz"
for suffix in pg neo4j es; do ALLOWED_LIST="$ALLOWED_LIST volumes/${SRC_PROJECT}_${suffix}.tar.gz"; done
SEEN_LIST=""

is_allowed() {  # $1=rel
  local rel="$1" name
  # shellcheck disable=SC2086  # ALLOWED_LIST は空白区切りの固定名の集合＝意図的な word-splitting
  for name in $ALLOWED_LIST; do
    case "$rel" in "$name") return 0 ;; esac
  done
  return 1
}
is_seen() {  # $1=rel
  local rel="$1" name
  # shellcheck disable=SC2086
  for name in $SEEN_LIST; do
    case "$rel" in "$name") return 0 ;; esac
  done
  return 1
}
mark_seen() { SEEN_LIST="$SEEN_LIST $1"; }

SUM_COUNT=0
while IFS= read -r line; do
  [[ "$line" =~ ^([0-9a-f]{64})\ \ (.+)$ ]] || continue
  expected="${BASH_REMATCH[1]}"
  rel="${BASH_REMATCH[2]}"
  if ! is_allowed "$rel"; then
    fail "MANIFEST に許可されていない復元対象があります: $rel"
    exit 1
  fi
  if is_seen "$rel"; then
    fail "MANIFEST に同じ復元対象が重複しています: $rel"
    exit 1
  fi
  payload="$SRC/$rel"
  if [ ! -f "$payload" ] || [ -L "$payload" ]; then
    fail "MANIFEST の復元対象が通常ファイルではありません: $rel"
    exit 1
  fi
  note "$rel を照合中..."
  actual="$(sherpa_sha256_hex "$payload")"
  if [ "$actual" != "$expected" ]; then
    fail "sha256 が一致しないファイルがあります: $rel"
    fail "復元を中止します（何も変更していません）。"
    exit 1
  fi
  mark_seen "$rel"
  SUM_COUNT=$((SUM_COUNT + 1))
done < <(sed -n '/^\[sha256\]$/,$p' "$MANIFEST")

if [ "$SUM_COUNT" = 0 ]; then
  fail "MANIFEST に sha256 が1件もありません（バックアップが途中で失敗している疑い）: $MANIFEST"
  exit 1
fi

# checksum 対象外の追加 payload も拒否する。旧実装は volumes/*.tar.gz を glob していたため、
# MANIFEST 外の victim.tar.gz を置くだけで任意名の Docker volume が削除対象になっていた。
while IFS= read -r -d '' payload; do
  rel="${payload#"$SRC/"}"
  [ "$rel" = MANIFEST ] && continue
  if ! is_allowed "$rel"; then
    fail "MANIFEST にないファイルがあります: ${rel}（復元対象へ混入させないため中止）"
    exit 1
  fi
  if ! is_seen "$rel"; then
    fail "MANIFEST にないファイルがあります: ${rel}（sha256 未照合）"
    exit 1
  fi
done < <(find "$SRC" -mindepth 1 ! -type d -print0)
ok "sha256 照合OK（$SUM_COUNT ファイル・未登録 payload なし）"

for required in users.tar.gz env "volumes/${SRC_PROJECT}_pg.tar.gz" "volumes/${SRC_PROJECT}_neo4j.tar.gz" "volumes/${SRC_PROJECT}_es.tar.gz"; do
  if ! is_seen "$required"; then
    fail "控えに必須の $required がありません。PostgreSQL（pg）・Neo4j・Elasticsearch（es）と個人領域・設定を同じ控えから揃えてください。何も変更していません。"
    exit 1
  fi
done

VOL_TARS=()
for suffix in pg neo4j es; do
  f="$SRC/volumes/${SRC_PROJECT}_${suffix}.tar.gz"
  VOL_TARS+=("$f")
done

# tar 自体を全件読めることを、volume や現在の個人領域へ触る前に確認する。
ARCHIVES=(${VOL_TARS[@]+"${VOL_TARS[@]}"})
[ -f "$SRC/users.tar.gz" ] && ARCHIVES+=("$SRC/users.tar.gz")
[ -f "$SRC/derived.tar.gz" ] && ARCHIVES+=("$SRC/derived.tar.gz")
# 同じ 1 回の読みで、展開した後の大きさに使う項目の数も数える。大きさは控えの記録を使い、無ければ中身を数える。
DOCKER_PAIRS=(); USERS_NEED_KB=0; DERIVED_NEED_KB=0
for f in ${ARCHIVES[@]+"${ARCHIVES[@]}"}; do
  case "${f#"$SRC/"}" in
    users.tar.gz) kind=users ;;
    derived.tar.gz) kind=derived ;;
    *) kind="$(basename "$f" .tar.gz)"; kind="${kind#"${SRC_PROJECT}_"}" ;;
  esac
  note "${f#"$SRC/"} の内容を検査中..."
  if ! measured="$("${PYTHON_BIN:-python3}" "$ROOT/scripts/lib/backup_archive.py" "$f" "$kind")"; then
    fail "検査に失敗しました: ${f#"$SRC/"}。何も変更していません。"
    exit 1
  fi
  kb="$(manifest_get "unpacked_kb_$kind")"
  case "$kb" in
    ''|*[!0-9]*)
      note "控えに展開した後の大きさの記録が無いため、中身を数えています: ${f#"$SRC/"}"
      kb="$measured" ;;
  esac
  case "$kind" in
    users) USERS_NEED_KB="$kb" ;;
    derived) DERIVED_NEED_KB="$kb" ;;
    *) DOCKER_PAIRS+=("$kb") ;;
  esac
done

if ! is_seen derived.tar.gz; then
  warn "この控えに派生物は含まれていません。以前の変換済み資料が残っていると、復元した検索データと混ざるおそれがあります。"
  warn "復元前に SHERPA_DERIVED_DIR に専用の空の場所を指定し、復元後は原本を確認して資料を取り込み直してください。"
fi
if [ "$CHECK_ONLY" = 1 ]; then
  ok "控えの検査完了。3つのデータベースと個人領域・設定が揃っています。復元は行っていません。"
  exit 0
fi

# 復元先は起動と同じ名前の箱。控えに書かれた元の名前へは落とさない。
sherpa_project || { fail "復元を中止します（何も変更していません）。"; exit 2; }
PROJECT="$SHERPA_PROJECT"

# 前の復元が途中で止まっていれば、同じ控えかを確かめる（違う控えは名前の打ち込みが要る）。
MANIFEST_SHA="$(sherpa_sha256_hex "$MANIFEST")"
MARKER="$(restore_marker_file "$PROJECT")"
if [ -e "$MARKER" ] || [ -L "$MARKER" ]; then
  if [ "$(restore_marker_get "$MARKER" manifest_sha256)" = "$MANIFEST_SHA" ]; then
    warn "前の復元が途中で止まっています。同じ控えなので、最初からやり直します。"
  else
    warn "前の復元が途中で止まっています（箱: ${PROJECT}・そのときの控え: $(restore_marker_get "$MARKER" backup)）。"
    warn "  今回の控えはそれと違います: $SRC"
    if [ "$YES" = "1" ]; then
      fail "違う控えで続けるため、YES=1 では進めません（何も変更していません）。端末から打ち込みで確かめてください。"
      exit 1
    fi
    printf '違う控えで復元するなら、箱の名前（%s）を入力してください: ' "$PROJECT"
    read -r answer || answer=""
    if [ "$answer" != "$PROJECT" ]; then echo "名前が一致しません。中止しました（何も変更していません）。"; exit 0; fi
  fi
fi

# --- 2. 対象の決定 ------------------------------------------------------------------
ENV_FILE="$(sherpa_dotenv_file)"
STAMP="$(date +%Y%m%d-%H%M%S)"

[[ "$PROJECT" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || {
  fail "復元先 compose project 名が不正です: $PROJECT"; exit 1;
}
if [ -n "$REPLACE" ] && [ "$REPLACE" != "$PROJECT" ]; then
  fail "REPLACE=${REPLACE} は復元先の箱の名前（${PROJECT}）と違います。復元を中止します（何も変更していません）。"
  exit 1
fi

# 現在領域の退避先が既にある場合や、repo/backup 自体を包含する広すぎる path は、volume を消す前に拒否する。
# パスは区切り文字で埋め込まず、別々の引数で渡す（パスに : があっても分かれない）。
check_restore_target() {  # $1=表示名 $2=復元先 $3=控えの中の tar
  local label="$1" dir="$2" archive="$3"
  [ -f "$SRC/$archive" ] || return 0
  if [ "$dir" = / ] || path_contains "$dir" "$ROOT" || paths_overlap "$dir" "$SRC"; then
    fail "$label の復元先が広すぎるか、repo/バックアップ元と重なっています: $dir"
    exit 1
  fi
  if [ -e "$dir.before-restore-$STAMP" ] || [ -L "$dir.before-restore-$STAMP" ]; then
    fail "$label の退避先が既にあります: $dir.before-restore-$STAMP"
    exit 1
  fi
}
check_restore_target "個人領域" "$USERS" users.tar.gz
check_restore_target "派生物" "$DERIVED" derived.tar.gz
if paths_overlap "$USERS" "$DERIVED"; then
  fail "個人領域と派生物の復元先が重なっています: $USERS / $DERIVED"
  exit 1
fi

# 複製（別の名前の箱へ戻す）では、控えを取った元の環境の置き場（個人領域・派生物）を使わせない。
# 展開するものの有無によらず、今の 2 つの置き場を、控えの元の 2 つの置き場（この機械で解いた実効のパス）と比べる。
# 同じ実体か重なれば止める。控えの host が今と違っても止める（名前を変えた同じ機械・同じ共有のストレージを
# 見分けられない）。host が違うときだけ、ALLOW_SAME_PLACE に置き場の絶対パスを完全一致で書けば続ける。
SRC_HOST="$(manifest_get host)"
NOW_HOST="$(hostname)"
SAME_MACHINE=0
if [ -z "$SRC_HOST" ] || [ -z "$NOW_HOST" ] || [ "$SRC_HOST" = "$NOW_HOST" ]; then SAME_MACHINE=1; fi  # 分からないときは同じ機械として扱う
clone_refuse() {  # $@=理由の行
  local line
  for line in "$@"; do fail "$line"; done
  fail "  別の名前の環境へ写すときは、SHERPA_USERS_DIR・SHERPA_DERIVED_DIR を新しい置き場にしてください。何も変更していません。"
  fail "  設定を直すまで起動しないでください（make start しない）。"
  exit 1
}
same_place_allowed() {  # $1=今の置き場。ALLOW_SAME_PLACE の行のどれかと完全一致すれば 0
  local line
  [ -n "${ALLOW_SAME_PLACE:-}" ] || return 1
  while IFS= read -r line; do
    [ "$line" = "$1" ] && return 0
  done <<<"${ALLOW_SAME_PLACE:-}"
  return 1
}
check_clone_place() {  # $1=元の置き場の表示名 $2=控えに書かれた元の置き場（空なら記録なし）
  local old_label="$1" old_dir="$2" label dir
  if [ -z "$old_dir" ]; then
    clone_refuse "この控えには、元の環境（${SRC_PROJECT}）の${old_label}の置き場の記録がありません（古い版で取った控え）。複製では、置き場が重ならないことを確かめられないため止めます。" \
      "  元の環境で、今の版の make backup を使って控えを取り直してください（個人領域と派生物の両方の置き場を書きます）。"
  fi
  old_dir="$(abspath "$old_dir")"
  for label in 個人領域 派生物; do
    if [ "$label" = 個人領域 ]; then dir="$USERS"; else dir="$DERIVED"; fi
    paths_overlap "$dir" "$old_dir" || continue
    if [ "$SAME_MACHINE" = 1 ]; then
      clone_refuse "$label の置き場が、控えを取った元の環境（${SRC_PROJECT}）の${old_label}と同じ場所か重なっています: $dir / $old_dir"
    fi
    if same_place_allowed "$dir"; then
      warn "$label の置き場は、控えの元（${SRC_HOST:-不明} の ${SRC_PROJECT}）の${old_label}と同じ場所ですが、ALLOW_SAME_PLACE で確かめ済みのため続けます: $dir"
      warn "  今の内容は .before-restore へ退避します。"
      continue
    fi
    clone_refuse "$label の置き場が、控えを取った元の環境（${SRC_HOST:-不明} の ${SRC_PROJECT}）の${old_label}と同じ場所か重なっています: $dir / $old_dir" \
      "  控えの機械の名前（${SRC_HOST:-不明}）は今の機械（${NOW_HOST}）と違いますが、名前を変えた同じ機械や、同じ共有のストレージを見ている別の機械かもしれないため止めます。" \
      "  確かめ方: この機械で df -P \"$dir\" を、控えを取った機械で df -P \"$old_dir\" を流し、1 列目（どこの記憶装置か）が同じ共有のストレージ（NFS・SMB など）を指していないこと、控えを取った機械の元の置き場が今も別にあることを見ます。" \
      "  別の機械の別の場所と確かめたときだけ、置き場ごとに絶対パスを書いて再実行します（2 つなら改行で区切る）: ALLOW_SAME_PLACE=$dir" \
      "  YES=1・REPLACE= はこの確かめの代わりになりません。"
  done
}
if [ "$SRC_PROJECT" != "$PROJECT" ]; then
  check_clone_place "個人領域" "$(manifest_get users_dir)"
  check_clone_place "派生物" "$(manifest_get derived_dir)"
fi

APP_RUNNING=""
# アプリの稼働判定は project 名に依らない（pid ファイルはこのリポジトリのアプリを指す・RV）。
if APP_RUNNING="$(live_matching_pid "$APP_PID_FILE" "$APP_PROC_NEEDLE" 2>/dev/null)" \
   || APP_RUNNING="$(live_matching_pid "$WORKER_PID_FILE" "$WORKER_PROC_NEEDLE" 2>/dev/null)"; then   # 取り込みワーカーも書き込む
  fail "アプリが稼働中です（pid=${APP_RUNNING}）。個人領域/ストアへの書込みを止めるため、make stop してから再実行してください。"
  exit 1
fi

EXISTING=()   # 復元先にもうある箱（消して作り直す）
if [ ${#VOL_TARS[@]} -gt 0 ]; then
  # docker の呼び出しは SHERPA_DOCKER で差し替え可能（install_offline_kit.sh は sudo docker 運用のとき
# DOCKER_CMD="sudo docker" をここへ渡す。以前は素の docker 固定で、その経路では必ず失敗していた・RV）。
_docker() { ${SHERPA_DOCKER:-docker} "$@"; }
list_volumes() { _docker volume ls --format '{{.Name}}'; }
volume_listed() {  # $1=箱の名前。直前に取った一覧（ALL_VOLUMES）にあれば 0
  case $'\n'"$ALL_VOLUMES"$'\n' in *$'\n'"$1"$'\n'*) return 0 ;; esac
  return 1
}
is_existing() {  # $1=箱の名前。確認で承認した箱の一覧にあれば 0
  local v
  for v in ${EXISTING[@]+"${EXISTING[@]}"}; do [ "$v" = "$1" ] && return 0; done
  return 1
}
# 対象の箱を参照するコンテナ（停止中も含む）を確かめる。照会に失敗するか、1 本でも参照があれば何も消さずに止める。
check_attached() {
  local f base vol attached all="" cname cstate
  for f in "${VOL_TARS[@]}"; do
    base="$(basename "$f" .tar.gz)"
    vol="${base/#${SRC_PROJECT}_/${PROJECT}_}"
    if ! attached="$(_docker ps -a --format '{{.Names}}\t{{.State}}' --filter "volume=$vol" 2>/dev/null)"; then
      fail "箱 ${vol} を参照するコンテナを照会できません。復元を中止します（何も変更していません）。"
      exit 1
    fi
    all="${all}${all:+$'\n'}$attached"
  done
  all="$(printf '%s\n' "$all" | sed '/^$/d' | sort -u)"
  if [ -n "$all" ]; then
    fail "ボリュームを参照しているコンテナがあります（稼働中/停止中を問わず、掴まれたままでは差し替えられません）:"
    while IFS=$'\t' read -r cname cstate; do fail "    ${cname}（${cstate}）"; done <<<"$all"
    fail "  make stop（compose down＝コンテナは削除・ボリュームは残る）を実行してから再実行してください。"
    fail "  compose 管理外のコンテナなら docker rm <名前> で外してください。何も変更していません。"
    exit 1
  fi
}
command -v docker >/dev/null 2>&1 || { fail "docker が見つかりません（ボリュームの復元に必要）"; exit 1; }
  _docker info >/dev/null 2>&1 || { fail "Docker が起動していません"; exit 1; }
  # ボリューム名はバックアップ時のもの（<元project>_pg）。復元先 project が違えば接頭辞を付け替える。
  # 参照コンテナは**停止中も含めて**（docker ps -a）検出する。`docker volume rm` は停止中のコンテナが
  # 掴んでいるだけでも失敗し、削除ループの途中で止まると「pg だけ backup 版・他は現状」の部分復元に
  # なる（RV 2026-08-18 実測: `backup --stop`（docker stop）直後の restore がこの経路で失敗）。
  # 1本でも参照があれば**何も消す前に**中止する。
  check_attached
  # 既にある箱を数える。照会に失敗したら「無い」とは見なさずに止める。
  if ! ALL_VOLUMES="$(list_volumes)"; then
    fail "Docker のボリュームの一覧を取れません。既にある箱を確かめられないため、復元を中止します（何も変更していません）。"
    exit 1
  fi
  for f in "${VOL_TARS[@]}"; do
    base="$(basename "$f" .tar.gz)"
    vol="${base/#${SRC_PROJECT}_/${PROJECT}_}"
    if volume_listed "$vol"; then EXISTING+=("$vol"); fi
  done
  IMAGES="$(_docker image ls --format '{{.Repository}}:{{.Tag}}' | grep -v '<none>' || true)"
  IMAGE=""
  for cand in postgres:16 ubuntu:24.04 neo4j:5-community sherpa/es-kuromoji:8.19.20; do
    if printf '%s\n' "$IMAGES" | grep -qxF "$cand"; then IMAGE="$cand"; break; fi
  done
  [ -n "$IMAGE" ] || { fail "tar を実行するための既知の docker イメージがありません"; exit 1; }
fi

# 消す前に、展開した後の大きさと置き場ごとの空きを比べる。足りなければ何も変えずに止まる。
check_space() {
  local lines="" i=0 pairs=() old line rc=0
  if [ ${#VOL_TARS[@]} -gt 0 ]; then
    for f in "${VOL_TARS[@]}"; do   # 消す箱の分は、消した後に空く（箱を 1 つずつ入れ替える途中の最大で比べる）
      base="$(basename "$f" .tar.gz)"; vol="${base/#${SRC_PROJECT}_/${PROJECT}_}"; old=0
      if is_existing "$vol"; then old="$(restore_volume_kb "$vol" || echo 0)"; fi
      pairs+=("${DOCKER_PAIRS[$i]}" "$old"); i=$((i + 1))
    done
    line="$(restore_space_docker || true)"
    lines="Docker の箱の置き場	$(restore_peak_kb "${pairs[@]}")	${line}"
    [ -n "$line" ] || lines="${lines}	"
  fi
  if [ -f "$SRC/users.tar.gz" ]; then
    line="$(restore_space_host "$(dirname "$USERS")" || printf '\t')"
    lines="${lines}${lines:+$'\n'}個人領域	${USERS_NEED_KB}	${line}"
  fi
  if [ -f "$SRC/derived.tar.gz" ]; then
    line="$(restore_space_host "$(dirname "$DERIVED")" || printf '\t')"
    lines="${lines}${lines:+$'\n'}派生物	${DERIVED_NEED_KB}	${line}"
  fi
  [ -n "$lines" ] || return 0
  echo "展開した後の大きさと空き:"
  printf '%s\n' "$lines" | restore_space_compare || rc=$?
  case "$rc" in
    0) ;;
    2) warn "空きの分からない置き場があります。確かめずに進みます（足りないと途中で止まり、同じ控えでのやり直しが要ります）。" ;;
    *) fail "空きが足りません。復元を中止します（何も変更していません）。不要なファイルを消すか、置き場を広げてから再実行してください。"
       exit 1 ;;
  esac
}
check_space

echo "=== Slouch 復元 ==="
echo "控えを取った環境:  ${SRC_PROJECT}（$(manifest_get created) / $(manifest_get version) / $(manifest_get host)）"
echo "控えの場所:        $SRC"
echo "復元先の環境:      ${PROJECT}（設定ファイル: $ENV_FILE$([ -f "$ENV_FILE" ] || printf ' ※無し')）"
if [ ${#EXISTING[@]} -gt 0 ]; then
  echo "消す箱:            ${EXISTING[*]}（消して作り直す）"
elif [ ${#VOL_TARS[@]} -gt 0 ]; then
  echo "消す箱:            なし（新しく作る）"
else
  echo "消す箱:            なし（控えに箱が無い）"
fi
[ -f "$SRC/users.tar.gz" ]   && echo "個人領域:          $USERS  （今の内容は $USERS.before-restore-$STAMP へ退避）"
if [ -f "$SRC/derived.tar.gz" ]; then
  echo "派生物:            $DERIVED  （今の内容は $DERIVED.before-restore-$STAMP へ退避）"
else
  echo "派生物:            復元しません。$DERIVED の内容はそのまま残ります。"
fi
[ -f "$SRC/env" ]            && echo ".env:              上書きしない（$ENV_FILE と差分があれば表示のみ）"
echo ""
if [ ${#EXISTING[@]} -gt 0 ]; then
  echo "既にある箱（${EXISTING[*]}）の中身は消えます。残したいなら先に make backup をもう1つ取ってください。"
  if [ "$REPLACE" = "$PROJECT" ]; then
    :
  elif [ "$YES" = "1" ]; then
    fail "既にある箱を置き換えるため、YES=1 だけでは進めません（何も変更していません）。"
    fail "  戻す先が ${PROJECT} の箱で正しければ、REPLACE=${PROJECT} を付けて再実行してください（make restore FROM=... YES=1 REPLACE=${PROJECT}）。"
    exit 1
  else
    printf '置き換えるなら、箱の名前（%s）を入力してください: ' "$PROJECT"
    read -r answer || answer=""
    if [ "$answer" != "$PROJECT" ]; then echo "名前が一致しません。中止しました（何も変更していません）。"; exit 0; fi
  fi
elif [ "$YES" != "1" ]; then
  printf '実行するなら yes と入力してください: '
  read -r answer || answer=""
  if [ "$answer" != "yes" ]; then echo "中止しました（何も変更していません）。"; exit 0; fi
fi

# --- 3. ボリューム ---------------------------------------------------------------------
# rm の前に、実際に展開に使うイメージ＋bind mount で全 tar が読めることを確かめる（ホスト側の
# `tar tzf` はコンテナ内の可読性を保証しない）。ここで転べば何も消していない。
for f in ${VOL_TARS[@]+"${VOL_TARS[@]}"}; do
  if ! _docker run --rm --entrypoint tar -v "$SRC/volumes:/b:ro" "$IMAGE" tzf "/b/$(basename "$f")" >/dev/null 2>&1; then
    fail "コンテナ内から $(basename "$f") を読めません（bind mount/権限/SELinux ラベルを確認）。何も変更していません。"
    exit 1
  fi
done
# 消す前にもう一度数え、確認のあとに現れた箱があれば、何も消さずに止める（消すのは承認した箱だけ）。
if [ ${#VOL_TARS[@]} -gt 0 ]; then
  if ! ALL_VOLUMES="$(list_volumes)"; then
    fail "Docker のボリュームの一覧を取れません。復元を中止します（何も変更していません）。"
    exit 1
  fi
  for f in "${VOL_TARS[@]}"; do
    base="$(basename "$f" .tar.gz)"
    vol="${base/#${SRC_PROJECT}_/${PROJECT}_}"
    if volume_listed "$vol" && ! is_existing "$vol"; then
      fail "確認のあとに箱 ${vol} が現れました。確かめていない箱は消さないため、復元を中止します（何も変更していません）。"
      exit 1
    fi
  done
  # 最初に消す前に、対象全部の参照をもう一度確かめる（途中まで消して止まる形にしない）。
  check_attached
fi
# 最初に消す・書き換える前に「復元の途中」の印を置く（全部済んだら消す。印がある間は起動を断る）。
place_marker() {
  local dir tmp
  dir="$(dirname "$MARKER")"
  if { [ -f "$SRC/users.tar.gz" ] && path_contains "$USERS" "$(abspath "$dir")"; } \
     || { [ -f "$SRC/derived.tar.gz" ] && path_contains "$DERIVED" "$(abspath "$dir")"; }; then
    fail "復元の途中の印の置き場（RUN_DIR: ${dir}）が、個人領域か派生物の中にあります。復元を中止します（何も変更していません）。"
    exit 1
  fi
  if ! mkdir -p "$dir" || ! tmp="$(mktemp "$dir/.restore-in-progress.XXXXXX")" \
     || ! printf 'backup=%s\nmanifest_sha256=%s\nstarted=%s\n' "$SRC" "$MANIFEST_SHA" "$(date +%Y-%m-%dT%H:%M:%S%z)" >"$tmp" \
     || ! mv -f "$tmp" "$MARKER"; then
    [ -z "${tmp:-}" ] || rm -f -- "$tmp"
    fail "復元の途中の印を置けません: ${MARKER}。復元を中止します（何も変更していません）。"
    exit 1
  fi
}
place_marker

# 箱はこの復元に固有の印を付けて作り、展開の直前に印が自分の値かを確かめる（別の操作が作った箱へ展開しない）。
RESTORE_ID="$(od -An -N8 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n' || true)"
RESTORE_ID="${RESTORE_ID:-$$-$STAMP}"
REMOVED=(); CREATED=(); FILLED=()
abort_volumes() {  # $1=止めた理由
  fail "$1"
  fail "  ここまでにしたこと: 消した箱=${REMOVED[*]:-なし} ／ 作った箱=${CREATED[*]:-なし} ／ 展開を終えた箱=${FILLED[*]:-なし}"
  fail "  個人領域・派生物にはまだ触れていません。原因を直してから、同じ控えで復元をやり直してください（それまで起動は断られます）。"
  exit 1
}
for f in ${VOL_TARS[@]+"${VOL_TARS[@]}"}; do
  base="$(basename "$f" .tar.gz)"
  vol="${base/#${SRC_PROJECT}_/${PROJECT}_}"
  note "ボリューム $vol を作り直して展開中..."
  if is_existing "$vol" && volume_listed "$vol"; then
    _docker volume rm "$vol" >/dev/null || abort_volumes "既存 volume を削除できません: ${vol}（何かが使用中でないか確認してください）"
    REMOVED+=("$vol")
  fi
  _docker volume create --label "sherpa.restore.id=$RESTORE_ID" "$vol" >/dev/null || abort_volumes "箱 ${vol} を作れません。"
  if ! label="$(_docker volume inspect --format '{{index .Labels "sherpa.restore.id"}}' "$vol" 2>/dev/null)"; then
    abort_volumes "作った箱 ${vol} の印を読めません。展開せずに止めます。"
  fi
  if [ "$label" != "$RESTORE_ID" ]; then
    abort_volumes "箱 ${vol} はこの復元が作った箱ではありません（別の操作が作った箱の疑い）。展開せずに止めます。"
  fi
  CREATED+=("$vol")
  _docker run --rm --entrypoint tar -v "$vol:/v" -v "$SRC/volumes:/b:ro" "$IMAGE" \
    xzf "/b/$(basename "$f")" --numeric-owner -C /v || abort_volumes "箱 ${vol} への展開に失敗しました。"
  note "$vol の展開結果を照合中..."
  _docker run --rm --entrypoint tar -v "$vol:/v:ro" -v "$SRC/volumes:/b:ro" "$IMAGE" \
    dzf "/b/$(basename "$f")" --numeric-owner -C /v >/dev/null 2>&1 \
    || abort_volumes "箱 ${vol} と控えの照合に失敗しました。"
  FILLED+=("$vol")
  ok "$vol"
done

# --- 4. 個人領域・派生物（今のものは退避してから展開） --------------------------------------
restore_dir() {  # $1=tar $2=展開先
  local tar="$1" dir="$2" parent tmp before
  parent="$(dirname "$dir")"
  before="$dir.before-restore-$STAMP"
  if ! mkdir -p "$parent"; then
    fail "復元先の親ディレクトリを作れません: $parent"
    return 1
  fi
  if ! tmp="$(mktemp -d "$parent/.sherpa-restore-$(basename "$dir").XXXXXX")"; then
    fail "復元用の一時ディレクトリを作れません: $parent"
    return 1
  fi
  if ! tar xzf "$tar" -C "$tmp"; then
    rm -rf -- "$tmp"
    fail "展開に失敗しました: ${tar}（現在の $dir は変更していません）"
    return 1
  fi
  if [ -e "$dir" ]; then
    if ! mv "$dir" "$before"; then
      rm -rf -- "$tmp"
      fail "現在の内容を退避できません: $dir → $before"
      return 1
    fi
    note "今の内容を退避: $before"
  elif [ -L "$dir" ]; then
    if ! mv "$dir" "$before"; then
      rm -rf -- "$tmp"
      fail "現在の symlink を退避できません: $dir → $before"
      return 1
    fi
    note "今の symlink を退避: $before"
  fi
  if ! mv "$tmp" "$dir"; then
    if [ -e "$before" ] || [ -L "$before" ]; then mv "$before" "$dir"; fi
    rm -rf -- "$tmp"
    fail "復元済みディレクトリへの切替に失敗しました: $dir"
    return 1
  fi
  ok "$dir"
}
abort_dirs() {
  fail "  原因を直してから、同じ控えで復元をやり直してください（それまで起動は断られます）。"
  exit 1
}
if [ -f "$SRC/users.tar.gz" ]; then restore_dir "$SRC/users.tar.gz" "$USERS" || abort_dirs; fi
if [ -f "$SRC/derived.tar.gz" ]; then restore_dir "$SRC/derived.tar.gz" "$DERIVED" || abort_dirs; fi
rm -f -- "$MARKER"

# --- 5. env は上書きしない -----------------------------------------------------------------
if [ -f "$SRC/env" ]; then
  if [ -f "$ENV_FILE" ]; then
    if diff -q "$SRC/env" "$ENV_FILE" >/dev/null 2>&1; then
      ok ".env はバックアップと同一（${ENV_FILE}）"
    else
      warn ".env に差分があります（上書きしていません・必要なら手で反映）: $ENV_FILE ← $SRC/env"
      # API key/password を端末ログへ漏らさない。差分行から変数名だけを抽出し、値は一切表示しない。
      CHANGED_KEYS="$(diff -U0 "$ENV_FILE" "$SRC/env" \
        | sed -nE 's/^[+-][[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)=.*/\2/p' \
        | sort -u | paste -sd ', ' - || true)"
      if [ -n "$CHANGED_KEYS" ]; then
        warn "  差分のあるキー（値は秘密保護のため非表示）: $CHANGED_KEYS"
      else
        warn "  変数値以外（コメント/書式）に差分があります。値は表示しません。"
      fi
    fi
  else
    warn "現在の .env がありません（${ENV_FILE}）。バックアップの $SRC/env を参考に用意してください（自動では置きません）。"
  fi
fi

echo ""
ok "復元完了。PostgreSQL・Neo4j・Elasticsearch の展開結果を照合しました。"
note "make start 後に管理画面の動作確認で、全文検索とグラフを MCP から利用できるか確認してください。"
