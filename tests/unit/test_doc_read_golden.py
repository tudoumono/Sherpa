"""文書の読み取り（部品 `sherpa.original_read`）の回帰試験（原本の読み取りを部品へ分ける前後で、戻り値が 1 字も変わらないことの網）。

実物（`fixtures/` の原本）と合成（コードで作った原本）のケースごとに、戻り値の列・伏せ字の関数が受け取った文字列の列・
時間の予算の tick の記録の SHA-256 と件数を期待値（`tests/unit/goldens/doc_read/`）と突き合わせる。
期待値の作り直しは `scripts/golden/doc_read_golden.py --write`、違いの中身は `scripts/golden/doc_read_golden.py --diff <git-ref>` で見る。
"""
from __future__ import annotations

import pytest

from _internal_data import exported_cases

import _doc_read_golden as dg

pytestmark = pytest.mark.unit


def _check(name: str, expected: dict) -> None:
    got = dg.snapshot(dg.case_text(name))
    if got == expected:
        return
    pytest.fail(f"{name}: 読み取りの戻り値が期待値と違う（scripts/golden/doc_read_golden.py --diff HEAD --case '{name}' で中身を見る）\n"
                + "\n".join(dg.diff_rows(expected, got)))


def test_every_case_has_a_golden():
    for path, names in ((dg.FIXTURE_GOLDEN, dg.fixture_cases()), (dg.SYNTHETIC_GOLDEN, dg.synthetic_cases())):
        expected = dg.read_golden(path)
        missing = [n for n in names if n not in expected]
        stale = sorted(n for n in exported_cases(expected) if n not in names)
        assert not missing and not stale, f"期待値が無い: {missing} / ケースが無い: {stale}（scripts/golden/doc_read_golden.py --write）"


@pytest.mark.parametrize("name", dg.synthetic_cases())
def test_synthetic_reads_match_golden(name):
    _check(name, dg.read_golden(dg.SYNTHETIC_GOLDEN)[name])


@pytest.mark.slow
@pytest.mark.parametrize("rel", dg.fixture_cases())
def test_fixture_reads_match_golden(rel):
    _check(rel, dg.read_golden(dg.FIXTURE_GOLDEN)[rel])


def test_the_case_runner_restores_what_it_replaces():
    """ケースの実行は、差し替えた時間の予算・環境変数・キャッシュを元に戻す（ほかの試験へ漏らさない）。"""
    import os

    from sherpa.original_read import base
    before_budget, before_env = base._TimeBudget, {name: os.environ.get(name) for name in dg.ENV}
    dg.case_payload("page_specs")
    dg.case_payload("xlsx_time")
    assert base._TimeBudget is before_budget
    assert {name: os.environ.get(name) for name in dg.ENV} == before_env
    assert not base._cache
