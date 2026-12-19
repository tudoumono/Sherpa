"""内部リポジトリの評価セットだけに依存する試験の判定。"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PUBLIC = not (ROOT / "scripts/release/export_public.sh").exists() and not (ROOT / "eval").exists()

_LARGE_BOOK = "eval/excel_ja/inputs/JPX-019.xlsx"


def exported_cases(expected):
    """公開時に容量のため除外する1冊だけを期待値の一覧から外す。"""
    if PUBLIC and not (ROOT / "fixtures" / _LARGE_BOOK).exists():
        return [key for key in expected if key not in {_LARGE_BOOK, "fixtures/" + _LARGE_BOOK}]
    return list(expected)


def linux_pdf_snapshot(expected):
    """PDFium が Linux で描画した埋め込み画像と、それに由来するハッシュを一組で照合する。"""
    if sys.platform != "linux":
        return expected
    variants = json.loads((Path(__file__).parent / "goldens/pdf-linux.json").read_text(encoding="utf-8"))
    return {key: variants.get(value, value) if key.endswith("sha256") else value
            for key, value in expected.items()}
