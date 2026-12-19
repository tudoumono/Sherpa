"""外部のサービスに触れない関数の回帰試験（関数を割る前後で、戻り値・例外・鍵の並びが 1 字も変わらないことの網）。

関数ごとのケース（`_function_golden_cases_<名前>.py`）を流し、期待値（`tests/unit/goldens/functions/<名前>.json`）と鍵の並びまで突き合わせる。
期待値の作り直しは `scripts/golden/function_golden.py --write`、違いの中身は `scripts/golden/function_golden.py --diff <git-ref>` で見る。
"""
from __future__ import annotations

import sys

import pytest

from _internal_data import exported_cases

import _function_golden as fg

pytestmark = pytest.mark.unit


def _params():
    """ケースのモジュールの `SLOW`（1 秒近くかかるケース）には印 slow を付ける。"""
    out = []
    for func in fg.FUNCTIONS:
        slow = getattr(fg.cases_module(func), "SLOW", ())
        out.extend(pytest.param(func, case, marks=pytest.mark.slow) if case in slow else (func, case)
                   for case in fg.case_names(func))
    return out


def test_every_case_has_a_golden():
    have = {p.stem for p in fg.GOLDEN_DIR.glob("*.json")}
    assert have == set(fg.FUNCTIONS), "期待値と関数が合わない（scripts/golden/function_golden.py --write）"
    for func in fg.FUNCTIONS:
        assert exported_cases(fg.read_golden(func)) == fg.case_names(func), f"{func}: 期待値とケースが合わない"


@pytest.mark.parametrize("func,case", _params())
def test_case_matches_golden(func, case):
    expected = fg.read_golden(func)[case]
    if sys.platform == "linux" and (func, case) == ("codex_turn", "last_message_cleanup_fails"):
        # ディレクトリを unlink した時のエラーは macOS で EPERM、Linux で EISDIR。
        old = "codex last-message cleanup failed: PermissionError errno=1 "
        new = "codex last-message cleanup failed: IsADirectoryError errno=21 "
        expected = {**expected, "logs": [line.replace(old, new) for line in expected["logs"]]}
    got = fg.run_case(func, case)
    if fg.canonical(got) == fg.canonical(expected):
        return
    pytest.fail(f"{func}/{case}: 出力が期待値と違う（scripts/golden/function_golden.py --diff HEAD --case {func}/{case} で中身を見る）\n"
                + "\n".join(fg.diff_lines(expected, got, f"{func}/{case}")[:60]))


def test_metrics_from_answer_returns_exactly_the_metric_columns(tmp_path):
    """`upsert` は鍵が欠けても NULL を書くので、返す鍵の集合が列の一覧と同じことをここで確かめる。"""
    from sherpa.store import turn_metrics
    checked = 0
    for case in fg.case_names("metrics_from_answer"):
        try:
            out = fg.raw_case("metrics_from_answer", case, tmp_path)
        except TypeError:
            continue
        assert set(out) == set(turn_metrics._METRIC_COLUMNS), case
        assert len(out) == len(turn_metrics._METRIC_COLUMNS), case
        checked += 1
    assert checked >= 20
