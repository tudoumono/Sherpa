#!/usr/bin/env bash
# 画像内文字の読み取り（OCR）に使うモデルを取り出す。
#
#   ./scripts/ocr/fetch_ocr_models.sh              # data/ocr-models へ取得（既定）
#   SHERPA_OCR_MODEL_CACHE=/srv/sherpa/ocr-models ./scripts/ocr/fetch_ocr_models.sh
#
# 取得したフォルダは**そのままコピーして配れる**。閉域（インターネットに出られない）環境へは、
# ネットに出られる端末でこれを実行し、できたフォルダを丸ごと運んで同じ場所に置く。
#
# medium・small・mobile をすべて取る。どちらを使うかは SHERPA_OCR_MODEL（.env）で切り替える。
# モデルは配布物に同梱していない（法務確認前・`docker/ocr-models.lock.json` の
# distribution_policy 参照）。ここで取得するのは Apache-2.0 で公開されている公式モデル。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"

CACHE="${SHERPA_OCR_MODEL_CACHE:-$ROOT/data/ocr-models}"
VENV="$ROOT/.venv-ocr"
LOCK="$ROOT/docker/ocr-models.lock.json"

# paddleocr は共有ライブラリを要求する。無いと長い traceback で落ちるため、import の前に確かめて
# 手順を示す（Linux のみ・macOS には該当しない）。
if [ "$(uname -s)" = "Linux" ] && command -v ldconfig >/dev/null 2>&1; then
  _missing=""
  for _lib in libGL.so.1 libglib-2.0.so.0 libgomp.so.1; do
    ldconfig -p 2>/dev/null | grep -q "$_lib" || _missing="$_missing $_lib"
  done
  if [ -n "$_missing" ]; then
    echo "OCR に必要なライブラリが見つかりません:$_missing" >&2
    echo "  次を実行してから、もう一度 make ocr-models を実行してください:" >&2
    echo "  sudo apt-get install -y libgl1 libglib2.0-0 libgomp1" >&2
    exit 1
  fi
fi

# OCR の依存はコアと同居できない（コア=numpy 2.5系 / paddlex=numpy<2.4 必須）。
# そのため専用の venv を使う。無ければ作る。
if [ ! -x "$VENV/bin/python" ]; then
  echo "==> OCR 用の Python 環境を作ります（${VENV}）"
  python3 -m venv "$VENV"
  "$VENV/bin/pip" install -q --upgrade pip
fi
if ! "$VENV/bin/python" -c "import paddleocr" >/dev/null 2>&1; then
  echo "==> OCR の依存を入れます（数分かかります・約1.3GB）"
  "$VENV/bin/pip" install -r "$ROOT/requirements-ocr.txt"
fi

mkdir -p "$CACHE"
echo "==> モデルを取得します（medium・small・mobile の全部・合計約190MB）: $CACHE"
PADDLE_PDX_CACHE_HOME="$CACHE" "$VENV/bin/python" - "$LOCK" <<'PY'
import json
import os
import sys
from pathlib import Path

from paddleocr import PaddleOCR

# lock の sets に載せた det/rec を名前で明示して取得する（既定モデルは版が変わりうるため、固定したものだけを落とす）。
# SHERPA_OCR_MODEL で切り替えても閉域でダウンロードしないよう、全部の組を最初に入れる。
lock = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
for label, (det, rec) in lock["sets"].items():
    print(f"  {label}: {det} + {rec}")
    PaddleOCR(
        text_detection_model_name=det,
        text_recognition_model_name=rec,
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        device="cpu",
    )
print("downloaded into", os.environ["PADDLE_PDX_CACHE_HOME"])
PY

# 取得したものが「固定したモデルそのもの」か照合する。ここが合わないとワーカーは起動を拒む
# （別物のモデルで読み取って、精度が変わったことに気づけない状態を作らないため）。
echo "==> モデルを照合します"
PADDLE_PDX_CACHE_HOME="$CACHE" "$VENV/bin/python" - "$LOCK" <<'PY'
import json
import sys
from pathlib import Path

sys.path.insert(0, ".")
from sherpa.ingest import ocr_engine      # noqa: E402

lock = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
root = Path(ocr_engine._default_cache_home()) / "official_models"
ng = 0
for model in lock["models"]:
    actual = ocr_engine._tree_digest(root / model["name"])
    ok = actual == model["tree_sha256"]
    print(f"  {'OK  ' if ok else 'NG  '}{model['name']}")
    if not ok:
        ng += 1
        print(f"      期待 {model['tree_sha256']}")
        print(f"      実際 {actual}")
availability = ocr_engine.paddle_availability()
print(f"  ワーカーから見た状態: available={availability.available} reason={availability.unavailable_reason}")
if ng or not availability.model_hashes_valid:
    raise SystemExit("モデルが固定した内容と一致しません（上流の更新が疑われます）")
PY

echo
echo "用意できました: $CACHE"
echo "  閉域環境へ持っていく場合は、このフォルダを丸ごとコピーして同じ場所に置いてください。"
