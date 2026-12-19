"""取り込みの回（`ingest/runs/`）の取り込みの出力の回帰試験（部品の形を変えても出力が変わらないことの網）。

偽の Neo4j・偽の ES・記録つきの Webhook の上で各ケースを流し、期待値（tests/integration/goldens/worker/<ケース名>.json）と突き合わせる。
本物の Postgres は `tests/conftest.py` の使い捨て DB。期待値の作り直しとコミット間の比較は `scripts/golden/worker_golden.py`。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import _worker_golden as wg

pytestmark = pytest.mark.integration


def _assert_matches(name, got):
    expected = wg.read_golden(name)
    if wg.canonical(got) == wg.canonical(expected):
        return
    pytest.fail(f"{name}: 出力が期待値と違う（sha256 {wg.digest(expected)[:12]} -> {wg.digest(got)[:12]}）\n"
                + "\n".join(wg.diff_rows(expected, got)))


def test_every_case_has_a_golden():
    names = wg.case_names()
    stale = sorted(p.stem for p in wg.GOLDEN_DIR.glob("*.json") if p.stem not in names)
    missing = [n for n in names if not wg.golden_path(n).is_file()]
    assert not missing and not stale, f"期待値が無い: {missing} / ケースが無い: {stale}（scripts/golden/worker_golden.py --write）"


@pytest.mark.parametrize("name", wg.case_names())
def test_worker_output_matches_golden(name, tmp_path):
    snap = wg.run_case(name, tmp_path)
    assert snap["es_stray"] == [], f"偽の ES が知らない通信を受けた: {snap['es_stray']}"
    _assert_matches(name, snap)


@pytest.mark.skipif(not os.environ.get("WORKER_GOLDEN_DUMP"), reason="scripts/golden/worker_golden.py が子プロセスで使う")
def test_dump_for_tool(tmp_path):
    """道具用: 環境変数 `WORKER_GOLDEN_DUMP`（出力先の JSON）・`WORKER_GOLDEN_CASES`（カンマ区切り）で指定されたケースを流して書き出す。"""
    import sherpa
    expect = os.environ["WORKER_GOLDEN_REPO"]
    assert Path(sherpa.__file__).resolve().parents[1] == Path(expect).resolve(), f"sherpa が {expect} から読まれていません: {sherpa.__file__}"
    names = [n for n in os.environ.get("WORKER_GOLDEN_CASES", "").split(",") if n] or wg.case_names()
    out = {}
    for n in names:
        try:
            out[n] = wg.run_case(n, tmp_path)
        except Exception as e:
            out[n] = {"error": f"{type(e).__name__}: {e}"}
    Path(os.environ["WORKER_GOLDEN_DUMP"]).write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
