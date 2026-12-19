"""利用統計（部品 `sherpa.store.usage_agg`）の SQL の流れの回帰試験（集計を部品へ分ける前後で、DB へ送る文・引数・順番と接続の数が変わらないことの網）。

置き場所 `usage_agg.base` の `_connect`・`_ensure` を偽の接続に差し替えて集計の関数を呼び、起きたことの列を期待値（`tests/unit/goldens/usage_sql/`）と突き合わせる。
差し替えが部品の中まで届かなければ記録が欠けて落ちる。期待値の作り直しは `scripts/golden/usage_golden.py --sql --write`、
違いの中身は `scripts/golden/usage_golden.py --sql --diff <git-ref>` で見る。
"""
from __future__ import annotations

import json

import pytest

import _usage_sql_golden as sg

pytestmark = pytest.mark.unit


def test_every_case_has_a_golden():
    have = sorted(p.stem for p in sg.GOLDEN_DIR.glob("*.json"))
    assert have == sorted(sg.CASES), "期待値とケースが合わない（scripts/golden/usage_golden.py --sql --write）"


@pytest.mark.parametrize("case", sorted(sg.CASES))
def test_sql_flow_matches_golden(case):
    got = sg.case_flow(case)
    expected = sg.read_golden(case)
    if json.dumps(got, sort_keys=True) != json.dumps(expected, sort_keys=True):
        pytest.fail(f"{case}: SQL の流れが期待値と違う（scripts/golden/usage_golden.py --sql --diff HEAD --case {case} で中身を見る）\n"
                    + "\n".join(sg.diff_rows(expected, got, case)))


def test_stats_reads_quality_runs_on_a_second_connection_after_the_first_closes():
    """集計は 1 本の接続の中で一時表を作って読み、閉じてから品質の採点を 2 本目の接続で読む。"""
    events = sg.case_flow("usage_stats")["events"]
    ops = [(e["op"], e["conn"]) for e in events]
    assert ops[0] == ("connect", 1) and ops.index(("close", 1)) < ops.index(("connect", 2)) and ops[-1] == ("close", 2)
    second = [e for e in events if e["conn"] == 2 and e["op"] == "execute"]
    assert len(second) == 1 and "FROM depth_quality_runs" in second[0]["sql"]
    first = [e["sql"] for e in events if e["conn"] == 1 and e["op"] == "execute"]
    assert first[0].startswith("SET LOCAL") and sum(s.startswith("CREATE TEMP TABLE") for s in first) == 6


def test_quality_run_and_its_audit_share_one_connection():
    events = sg.case_flow("record_depth_quality_run")["events"]
    assert [e["op"] for e in events] == ["connect", "execute", "audit_insert", "close"]
    assert {e["conn"] for e in events} == {1}
