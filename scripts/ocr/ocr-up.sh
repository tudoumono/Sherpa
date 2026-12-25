#!/usr/bin/env bash
# 画像内文字の読み取り（OCR）ワーカーを起動する。`make start` / `make up` から呼ばれる。
#
# **前提が揃っていなくても起動を止めない。** 何が足りないかを表示して、そのまま先へ進む。
# OCR は取り込みや検索の必須部品ではなく、揃っていなければ「読み取り結果が出ない」だけだから。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"

skip() { echo "  OCR（画像内文字の読み取り）は起動しません: $1"; exit 0; }

# .env の設定を読む（読み方は scripts/lib/run-common.sh に一本化: 明示指定 ＞ .env ＞ 既定）。
# shellcheck source=scripts/lib/run-common.sh
. "$ROOT/scripts/lib/run-common.sh"
sherpa_env_default SHERPA_OCR_ENABLED SHERPA_OCR_WORLD_ROOT SHERPA_OCR_MODEL_CACHE SHERPA_DERIVED_DIR SHERPA_OBSERVATION_DIR \
  SHERPA_OCR_MEMORY_LIMIT SHERPA_OCR_MEMORY_FIXED SHERPA_OCR_WORKERS SHERPA_OCR_CPUS SHERPA_OCR_THREADS

case "$(printf '%s' "${SHERPA_OCR_ENABLED:-1}" | tr '[:upper:]' '[:lower:]')" in
  0|false|no|off) skip "SHERPA_OCR_ENABLED で無効にしています" ;;
esac

MODEL_CACHE="${SHERPA_OCR_MODEL_CACHE:-$ROOT/data/ocr-models}"
if [ ! -d "$MODEL_CACHE/official_models" ]; then
  skip "モデルが未取得です（./scripts/ocr/fetch_ocr_models.sh で取得できます・約190MB）"
fi
export SHERPA_OCR_MODEL_CACHE="$MODEL_CACHE"

_ocr_python="${PYTHON_BIN:-python3}"
if [ -x "$ROOT/.venv/bin/python" ]; then _ocr_python="$ROOT/.venv/bin/python"; fi

# 登録が 0 件のときだけ、原本の代わりに同梱見本を読み取り専用で渡す。
export SHERPA_OCR_SAMPLES_ONLY=0
if [ -z "${SHERPA_OCR_WORLD_ROOT:-}" ]; then
  if ! SHERPA_OCR_WORLD_ROOT="$("$_ocr_python" - <<'PYTHON' 2>/dev/null
from pathlib import Path
from sherpa import store

rows = store.list_worlds_db()
if rows:
    row, = rows
    path = row["root_path"]
    if not isinstance(path, str) or not path.strip():
        raise ValueError("invalid root_path")
    print(path)
else:
    samples = Path.cwd() / "sherpa/ingest/ocr_samples"
    if samples.resolve(strict=True) != samples:
        raise ValueError("invalid sample path")
PYTHON
)"; then
    skip "資料フォルダの登録情報または同梱見本を確認できません。"
  fi
  if [ -z "$SHERPA_OCR_WORLD_ROOT" ]; then
    SHERPA_OCR_WORLD_ROOT="$ROOT/sherpa/ingest/ocr_samples"
    export SHERPA_OCR_SAMPLES_ONLY=1
    echo "  資料フォルダが未登録のため、OCR は見本だけを読み取ります。登録後は make up を実行してください。"
  fi
fi
if [ ! -d "$SHERPA_OCR_WORLD_ROOT" ]; then
  skip "資料フォルダに到達できません: $SHERPA_OCR_WORLD_ROOT"
fi
export SHERPA_OCR_WORLD_ROOT

# 観測の置き場（ここだけワーカーに書き込みを許す）。資料フォルダと派生物とは別の木にする。
mkdir -p "${SHERPA_OBSERVATION_DIR:-$ROOT/data/observations}"

# 並べる本数はメモリの割り振り（1 本あたりの上限×本数）が決める。割り振り済みならその値をそのまま使う。
# shellcheck source=scripts/lib/mem_budget.sh
. "$ROOT/scripts/lib/mem_budget.sh"
mem_budget_load_env
mem_budget_apply
OCR_WORKERS="${SHERPA_OCR_WORKERS_RESOLVED:-1}"
case "$OCR_WORKERS" in ""|*[!0-9]*|0) OCR_WORKERS=1 ;; esac
_ocr_want_workers="${SHERPA_OCR_WORKERS:-1}"
if [ "$(_mb_norm "$_ocr_want_workers")" = auto ]; then
  _ocr_auto_note="（自動）"
elif [ "$_ocr_want_workers" -gt "$OCR_WORKERS" ] 2>/dev/null; then
  echo "  OCR ワーカーは ${_ocr_want_workers} 本の希望をメモリか CPU が足りないため ${OCR_WORKERS} 本に減らします（make status で割り振りを確認できます。メモリを増やすか SHERPA_OCR_MEMORY_LIMIT を小さくするか、CPU を増やすか SHERPA_OCR_CPUS を小さくしてください）"
fi

echo "  OCR（画像内文字の読み取り）ワーカーを ${OCR_WORKERS} 本${_ocr_auto_note:-}で起動します..."
# コンテナに渡すコードの版（VERSION ＋ git のコミット・コミットが取れなければ VERSION のみ）。
SHERPA_APP_VERSION="$(tr -d '[:space:]' < "$ROOT/VERSION" 2>/dev/null || echo unknown)"
_ocr_commit="$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || true)"
# VERSION に既に `+<コミット>` があればそのまま使う。
case "$SHERPA_APP_VERSION" in *+*) ;; *) [ -n "$_ocr_commit" ] && SHERPA_APP_VERSION="$SHERPA_APP_VERSION+$_ocr_commit" ;; esac
export SHERPA_APP_VERSION

_ocr_image=sherpa/ocr-worker:paddleocr-3.7.0-cpu
export SHERPA_OCR_RUNTIME_IMAGE="$_ocr_image"
export COMPOSE_FILE="$ROOT/docker-compose.yml:$ROOT/docker/ocr/compose.version.yml"
_ocr_want=linux/amd64
_ocr_runtime="$ROOT/scripts/ocr/ocr_runtime.py"
SHERPA_OCR_CODE_DIGEST="$("$_ocr_python" "$_ocr_runtime" digest)"
export SHERPA_OCR_CODE_DIGEST

# 既存の配布イメージには起動時のコードを焼き込まない。
if ! _p="$(docker image inspect -f '{{.Os}}/{{.Architecture}}' "$_ocr_image" 2>/dev/null)"; then
  echo "  OCR ワーカーのイメージを作ります（初回のみ・数分かかります）..."
  sherpa_compose --profile ocr build ocr-worker
elif [ -z "$_p" ]; then
  echo "  【失敗】OCR のイメージの CPU を確認できません。" >&2
  exit 1
elif [ "$_p" != "$_ocr_want" ]; then
  _id="$(docker image inspect -f '{{.Id}}' "$_ocr_image")"
  _ocr_base="$(awk 'toupper($1)=="FROM"{print $2; exit}' "$ROOT/docker/ocr/Dockerfile")"
  _bp="$(docker image inspect -f '{{.Os}}/{{.Architecture}}' "$_ocr_base" 2>/dev/null || true)"
  if [ "$_bp" != "$_ocr_want" ] && ! docker pull -q --platform "$_ocr_want" "$_ocr_base" >/dev/null 2>&1; then
    echo "  【失敗】OCR のイメージを ${_ocr_want#*/} で作り直せないため、古いイメージには触れずに止めます。" >&2
    echo "    作り直しに要る素のイメージ（${_ocr_want#*/} 版）が手元に無く、取得もできませんでした。" >&2
    echo "    オンラインの状態でもう一度 make up を実行するか、素のイメージを用意してください。" >&2
    exit 1
  fi
  echo "  OCR のイメージを作り直しています..."
  if ! sherpa_compose --profile ocr build ocr-worker >/dev/null; then
    echo "  【失敗】OCR のイメージの作り直しに失敗しました。古いイメージはそのまま残しています。" >&2
    echo "    Docker の状態を確認し、もう一度 make up を実行してください。" >&2
    exit 1
  fi
  _new_id="$(docker image inspect -f '{{.Id}}' "$_ocr_image" 2>/dev/null || true)"
  _new_p="$(docker image inspect -f '{{.Os}}/{{.Architecture}}' "$_ocr_image" 2>/dev/null || true)"
  if [ -z "$_new_id" ] || [ "$_new_p" != "$_ocr_want" ]; then
    echo "  【失敗】作り直したイメージが ${_ocr_want#*/} になっていないため、古いイメージはそのまま残しています。" >&2
    exit 1
  fi
  if [ -n "$_id" ] && [ "$_id" != "$_new_id" ]; then
    _short="${_id#sha256:}"
    if docker rmi "$_id" >/dev/null 2>&1; then
      echo "  作り直しに成功したので、古いイメージを消しました（${_short:0:12}）"
    else
      echo "  古いイメージは使用中か、別の名前があるため残しました。" >&2
    fi
  fi
fi

SHERPA_OCR_RUNTIME_IMAGE="$("$_ocr_python" "$_ocr_runtime" image)"
if ! sherpa_compose --profile ocr up -d --no-build --pull never --scale ocr-worker="$OCR_WORKERS" ocr-worker; then
  echo "  【失敗】OCR ワーカーのコード更新に失敗しました。コードの読み取り権限と Docker の状態を確認してください。" >&2
  exit 1
fi
if [ "${VERBOSE:-0}" = 1 ]; then
  echo "    資料フォルダ（読み取り専用）: $SHERPA_OCR_WORLD_ROOT"
  echo "    モデル（読み取り専用）      : $MODEL_CACHE"
fi
