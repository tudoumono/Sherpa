"""内部リポジトリの評価セットだけに依存する試験の判定。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PUBLIC = not (ROOT / "scripts/export_public.sh").exists() and not (ROOT / "eval").exists()

_LARGE_BOOK = "eval/excel_ja/inputs/JPX-019.xlsx"


def exported_cases(expected):
    """公開時に容量のため除外する1冊だけを期待値の一覧から外す。"""
    if PUBLIC and not (ROOT / "fixtures" / _LARGE_BOOK).exists():
        return [key for key in expected if key not in {_LARGE_BOOK, "fixtures/" + _LARGE_BOOK}]
    return list(expected)
