"""API の応答・入力の型（`sherpa.api_models` ほかの pydantic のモデル）の回帰試験（型を部品へ分ける前後で、形と振る舞いが変わらないことの網）。

モデルごとに JSON スキーマ（validation・serialization・鍵の並びを含む）・継承の並び・欄の必須／既定値／別名・代表の値の書き出し・
型の違う値を拒んだときのエラーを期待値（`tests/unit/goldens/api_models/`）と突き合わせる。
期待値の作り直しは `scripts/golden/api_models_golden.py --write`、違いの中身は `scripts/golden/api_models_golden.py --diff <git-ref>` で見る。
"""
from __future__ import annotations

import pytest

import _api_models_golden as ag

pytestmark = pytest.mark.unit

_GOLDENS = {part: ag.read_golden(part) for part in ag.PARTS}


def test_every_model_has_a_golden():
    names = ag.cases()
    for part, expected in _GOLDENS.items():
        missing = [n for n in names if n not in expected]
        stale = sorted(n for n in expected if n not in names)
        assert not missing and not stale, f"{part}: 期待値が無い: {missing} / モデルが無い: {stale}（scripts/golden/api_models_golden.py --write）"


@pytest.mark.parametrize("name", ag.cases())
def test_model_matches_golden(name):
    got = ag.case_payload(name)
    expected = {part: _GOLDENS[part].get(name) for part in ag.PARTS}
    if got == expected:
        return
    pytest.fail(f"{name}: 型の形・振る舞いが期待値と違う（scripts/golden/api_models_golden.py --diff HEAD --case {name} で中身を見る）\n"
                + "\n".join(ag.diff_lines(expected, got, name)[:60]))
