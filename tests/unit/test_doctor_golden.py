"""環境の診断（部品 `scripts.doctor_parts`）の回帰試験（検査本体を部品へ分ける前後で、出力が 1 字も変わらないことの網）。

合成の設定と外の世界の応答のケースごとに、`run_all` の戻り値の全体（並び順を含む）・`format_report` の文字列・`main` の終了コード、
検査の関数ごとの戻り値、外部境界の呼ばれた順・ログの記録を期待値（`tests/unit/goldens/doctor/`）と突き合わせる。
期待値の作り直しは `scripts/golden/doctor_golden.py --write`、違いの中身は `scripts/golden/doctor_golden.py --diff <git-ref>` で見る。
"""
from __future__ import annotations

import pytest

import _doctor_golden as dg

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("real_mcp_window")]  # 診断は本物の窓口の確かめを通す


def _check(name: str) -> None:
    expected = dg.read_golden(dg.golden_path(name))[name]
    got = dg.case_payload(name)
    if got == expected:
        return
    pytest.fail(f"{name}: 診断の出力が期待値と違う（scripts/golden/doctor_golden.py --diff HEAD --case '{name}' で中身を見る）\n"
                + "\n".join(dg.diff_lines(expected, got, name)[:60]))


def test_every_case_has_a_golden():
    for path, names in ((dg.RUN_ALL_GOLDEN, dg.run_all_cases()), (dg.FUNCTIONS_GOLDEN, dg.function_cases())):
        expected = dg.read_golden(path)
        missing = [n for n in names if n not in expected]
        stale = sorted(n for n in expected if n not in names)
        assert not missing and not stale, f"期待値が無い: {missing} / ケースが無い: {stale}（scripts/golden/doctor_golden.py --write）"


@pytest.mark.parametrize("name", dg.run_all_cases())
def test_run_all_matches_golden(name):
    _check(name)


@pytest.mark.parametrize("name", dg.function_cases())
def test_check_function_matches_golden(name):
    _check(name)


def test_the_case_runner_restores_what_it_replaces():
    """ケースの実行は、差し替えた外部境界・環境変数・ログの差し替えを元に戻す（ほかの試験へ漏らさない）。"""
    import logging
    import os
    import shutil
    import subprocess
    import urllib.request

    import psycopg

    from sherpa import llm, required_tools, store

    names = (psycopg.connect, urllib.request.urlopen, shutil.which, subprocess.run, required_tools.snapshot,
             store.get_system_settings, llm._NO_REDIRECT_OPENER, logging.Logger.callHandlers)
    env = dict(os.environ)
    dg.case_payload("codex_sandbox_disabled")
    dg.case_payload("agent_resolution_fails_for_rows")
    assert (psycopg.connect, urllib.request.urlopen, shutil.which, subprocess.run, required_tools.snapshot,
            store.get_system_settings, llm._NO_REDIRECT_OPENER, logging.Logger.callHandlers) == names
    assert dict(os.environ) == env
