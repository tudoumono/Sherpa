"""部品 `sherpa.ingest.derived` の派生物（md・rag・ir）と各関数の戻り値の回帰試験（部品の中を分けても出力が変わらないことの網）。

凍結した入力（tests/unit/goldens/derived/input/）を通し、ケースごとの全ファイルの sha256 と戻り値を
期待値（tests/unit/goldens/derived/<ケース名>.json）と突き合わせる。期待値の作り直しは `scripts/golden/derived_golden.py --write`。
"""
from __future__ import annotations

import json
import sys

import pytest

import _derived_golden as dg

pytestmark = pytest.mark.unit


def _assert_matches(name, got):
    expected = dg.read_golden(name)
    if dg.digest(got) == dg.digest(expected):
        return
    # Linux の PDFium で位置情報が異なる2冊は、派生8ファイルを一組で照合する。
    if sys.platform == "linux" and "files" in expected:
        variants = json.loads((dg.GOLDEN_DIR / "pdf-linux.sha256").read_text(encoding="utf-8"))
        files = {key: variants.get(value, value) for key, value in expected["files"].items()}
        if dg.digest(got) == dg.digest({**expected, "files": files}):
            return
    pytest.fail(f"{name}: 出力が期待値と違う（sha256 {dg.digest(expected)[:12]} -> {dg.digest(got)[:12]}）\n"
                + "\n".join(dg.diff_rows(expected, got)))


@pytest.fixture(scope="module")
def snaps(tmp_path_factory):
    return dg.run_all(tmp_path_factory.mktemp("derived-golden"), redact=True)


def test_every_case_has_a_golden():
    stale = sorted(p.stem for p in dg.GOLDEN_DIR.glob("*.json") if p.stem not in dg.CASES)
    missing = [n for n in dg.CASES if not dg.golden_path(n).is_file()]
    assert not missing and not stale, f"期待値が無い: {missing} / ケースが無い: {stale}（scripts/golden/derived_golden.py --write）"


def test_first_build_matches_golden(tmp_path):
    _assert_matches("a_first_build", dg.run_all(tmp_path, redact=True, only={"a_first_build"})["a_first_build"])


@pytest.mark.slow
@pytest.mark.parametrize("name", [c for c in dg.CASES if c != "a_first_build"])
def test_derived_output_matches_golden(snaps, name):
    _assert_matches(name, snaps[name])
