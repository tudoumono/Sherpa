"""読み取りの道具（`sherpa/parts/read/kb_tools/`）の回帰試験（部品へ分ける・`run_tool` を割る前後で、出力が 1 字も変わらないことの網）。

一時の資料フォルダと派生領域に架空の資料を置いたケースごとに、道具とモジュールの関数の戻り値・例外・控えた点数と順位・
外部境界（ES・埋め込み・Neo4j・Postgres・rg）への問い合わせ・ログを期待値（`tests/unit/goldens/read_tools/`）と鍵の並びまで突き合わせる。
期待値の作り直しは `scripts/golden/read_tools_golden.py --write`、違いの中身は `scripts/golden/read_tools_golden.py --diff <git-ref>` で見る。
"""
from __future__ import annotations

import sys

import pytest

import _read_tools_golden as dg

pytestmark = pytest.mark.unit


def _params():
    return [pytest.param(n, marks=pytest.mark.slow) if dg._spec(n).get("slow") else n for n in dg.all_cases()]


def test_every_case_has_a_golden():
    names = dg.all_cases()
    have = {p.stem for p in dg.GOLDEN_DIR.glob("*.json")}
    missing = [n for n in names if n not in have]
    stale = sorted(have - set(names))
    assert len(names) == len(set(names)), "ケース名が重複している"
    assert not missing and not stale, f"期待値が無い: {missing} / ケースが無い: {stale}（scripts/golden/read_tools_golden.py --write）"


@pytest.mark.parametrize("name", _params())
def test_case_matches_golden(name):
    expected = dg.read_golden(name)
    got = dg.case_payload(name)
    if dg.same(got, expected):
        return
    if name == "pdf_page_image_render" and sys.platform == "linux":
        # PDFium の描画環境による PNG 容量差だけを、3回分まとめて照合する。
        for call, size in zip(expected["calls"][:3], (11715, 6415, 11715), strict=True):
            call["ret"][0]["size_bytes"] = size
        if dg.same(got, expected):
            return
    pytest.fail(f"{name}: 出力が期待値と違う（scripts/golden/read_tools_golden.py --diff HEAD --case '{name}' で中身を見る）\n"
                + "\n".join(dg.diff_lines(expected, got, name)[:60]))


def test_the_case_runner_restores_what_it_replaces():
    """ケースの実行は、差し替えた外部境界・環境変数・控えた点数と順位を元に戻す（ほかの試験へ漏らさない）。"""
    import os
    import subprocess
    import time
    import urllib.request

    import neo4j
    import psycopg

    from sherpa import llm, metering, path_rules, store

    def names():
        return (urllib.request.urlopen, llm._NO_REDIRECT_OPENER, neo4j.GraphDatabase.driver, store.get_system_settings,
                store.get_world_root, psycopg.connect, metering.record, time.monotonic, time.sleep, subprocess.Popen,
                os.open, os.fstat, os.fdopen, os.close, path_rules._last_good)

    before = names()
    env = dict(os.environ)
    dg.tools()._set_hit_scores([7.0])
    dg.tools()._set_hit_ranks([7])
    dg.case_payload("es_parent_return")
    dg.case_payload("os_fdopen_fails")
    assert names() == before
    assert dict(os.environ) == env
    assert dg.tools().pop_hit_scores() == [] and dg.tools().pop_hit_ranks() == []
