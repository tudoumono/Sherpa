#!/usr/bin/env bash
# restore.sh から読み込み、SRC の控えを検査して復元対象と必要な空き容量を決める。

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
ALLOWED_LIST="env users.tar.gz derived.tar.gz chat-extensions.tar.gz"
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

if [ -n "$(manifest_get chat_extensions_dir)" ] && ! is_seen chat-extensions.tar.gz; then
  fail "控えにプラグインの定義がありません。"; exit 1
fi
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
if is_seen chat-extensions.tar.gz; then ARCHIVES+=("$SRC/chat-extensions.tar.gz"); fi
DOCKER_PAIRS=(); USERS_NEED_KB=0; DERIVED_NEED_KB=0
for f in ${ARCHIVES[@]+"${ARCHIVES[@]}"}; do
  case "${f#"$SRC/"}" in
    chat-extensions.tar.gz) kind=plugins ;;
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
    plugins) PLUGINS_NEED_KB="$measured" ;;
    users) USERS_NEED_KB="$kb" ;;
    derived) DERIVED_NEED_KB="$kb" ;;
    *) DOCKER_PAIRS+=("$kb") ;;
  esac
done

if ! is_seen derived.tar.gz; then
  warn "この控えに派生物は含まれていません。以前の変換済み資料が残っていると、復元した検索データと混ざるおそれがあります。"
  warn "復元前に SHERPA_DERIVED_DIR に専用の空の場所を指定し、復元後は原本を確認して資料を取り込み直してください。"
fi
