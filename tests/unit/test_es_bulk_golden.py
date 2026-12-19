"""`es.build.index_world`・検索が ES へ送る中身の回帰試験（ES の部品を分けても送る中身が変わらないことの網）。

外部境界（`urllib.request.urlopen`）を偽の ES に差し替えて、索引のマッピング・`_bulk` の各文書・`_meta`・
検索の本文を期待値（`tests/unit/goldens/es_bulk/<名前>.json`）と突き合わせる。期待値の作り直しは `scripts/golden/es_golden.py --write`。
"""
from __future__ import annotations

import pytest

import _es_golden as eg


def test_every_case_has_a_golden():
    missing = [n for n in eg.golden_names() if not eg.golden_path(n).is_file()]
    stale = sorted(p.stem for p in eg.GOLDEN_DIR.glob("*.json") if p.stem not in eg.golden_names())
    assert not missing and not stale, f"期待値が無い: {missing} / ケースが無い: {stale}（scripts/golden/es_golden.py --write）"


@pytest.mark.parametrize("name", eg.golden_names())
def test_es_requests_match_golden(name):
    got = eg.compute(name)
    expected = eg.read_golden(name)
    stray = got.get("stray")
    assert not stray, f"偽の ES を通らない通信がある: {stray}"
    if eg.digest(got) == eg.digest(expected):
        return
    pytest.fail(f"{name}: ES へ送る中身が期待値と違う（sha256 {eg.digest(expected)[:12]} -> {eg.digest(got)[:12]}）\n"
                + "\n".join(eg.diff_rows(expected, got)))
