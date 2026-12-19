#!/usr/bin/env bash
# OCR の推論の結果の取り置きの書き出し・読み込み（make ocr-cache-export・make ocr-cache-import）。運用環境の設定ファイル
# （SHERPA_ENV_FILE で差し替え可）を取り込んでから scripts/ocr/ocr_cache_carry.py を実行する。設定ファイルの中身は端末に出さない。
#   export  WORLD=<名前>  1 つの資料フォルダに絞る（省略で全部）
#           OUT=<ファイル> 中身のファイル（省略で data/backups/ocr-cache-<日時>.jsonl.gz。目録は <中身>.manifest.json）
#   import  FROM=<ファイル> 書き出した中身のファイル（必須）
#           MAP=旧=新[,旧=新] 資料フォルダの名前を付け替えて入れる
#           CHECK=1       確かめるだけで入れない
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"

_sherpa_env_file_explicit="${SHERPA_ENV_FILE:+1}"
export SHERPA_ENV_FILE="${SHERPA_ENV_FILE:-$ROOT/.env}"
if [ -n "$_sherpa_env_file_explicit" ] && [ ! -f "$SHERPA_ENV_FILE" ]; then
  echo "指定された SHERPA_ENV_FILE が見つかりません（通常ファイルではありません）" >&2
  exit 2
fi
# shellcheck source=scripts/lib/run-common.sh
. "$ROOT/scripts/lib/run-common.sh"
sherpa_source_dotenv "$SHERPA_ENV_FILE"

if [ -x "$ROOT/.venv/bin/python" ]; then
  PYTHON_BIN="${PYTHON_BIN:-$ROOT/.venv/bin/python}"
else
  PYTHON_BIN="${PYTHON_BIN:-python3}"
fi

args=()
case "${1:-}" in
  export)
    args+=(export)
    [ -z "${WORLD:-}" ] || args+=(--world "$WORLD")
    [ -z "${OUT:-}" ] || args+=(--out "$OUT")
    ;;
  import)
    if [ -z "${FROM:-}" ]; then
      echo "使い方: make ocr-cache-import FROM=<書き出した中身のファイル> [MAP=旧=新] [CHECK=1]" >&2
      exit 2
    fi
    args+=(import "$FROM")
    [ -z "${MAP:-}" ] || args+=(--map "$MAP")
    case "${CHECK:-0}" in 1|yes|true) args+=(--check) ;; esac
    ;;
  *)
    echo "使い方: $0 export|import" >&2
    exit 2
    ;;
esac

exec "$PYTHON_BIN" "$ROOT/scripts/ocr/ocr_cache_carry.py" "${args[@]}"
