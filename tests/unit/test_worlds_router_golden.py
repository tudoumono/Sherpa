"""資料フォルダの管理のエンドポイント（`sherpa/routers/world_admin/`）の回帰試験（部品へ分ける前後で、出力が 1 字も変わらないことの網）。

合成の行と依存先の応答のケースごとに、応答の状態コード・Content-Type・本文の生の文字列・依存先の呼ばれた順と引数・ログ・
一時フォルダの前後の差、直接呼んだ関数の戻り値、ルートの並びと定数を期待値（`tests/unit/goldens/worlds_router/`）と突き合わせる。
期待値の作り直しは `scripts/golden/worlds_router_golden.py --write`、違いの中身は `scripts/golden/worlds_router_golden.py --diff <git-ref>` で見る。
"""
from __future__ import annotations

import functools

import pytest

import _worlds_router_golden as dg

pytestmark = pytest.mark.unit


@functools.cache
def _golden() -> dict:
    return dg.read_golden()


def test_every_case_has_a_golden():
    expected = _golden()
    names = dg.all_cases()
    missing = [n for n in names if n not in expected]
    stale = sorted(n for n in expected if n not in names)
    assert not missing and not stale, f"期待値が無い: {missing} / ケースが無い: {stale}（scripts/golden/worlds_router_golden.py --write）"


@pytest.mark.parametrize("name", dg.all_cases())
def test_case_matches_golden(name):
    expected = _golden()[name]
    got = dg.case_payload(name)
    if got == expected:
        return
    pytest.fail(f"{name}: 出力が期待値と違う（scripts/golden/worlds_router_golden.py --diff HEAD --case '{name}' で中身を見る）\n"
                + "\n".join(dg.diff_lines(expected, got, name)[:60]))


def test_the_case_runner_restores_what_it_replaces():
    """ケースの実行は、差し替えた外部境界・部品の名前・作り置き・環境変数を元に戻す（ほかの試験へ漏らさない）。"""
    import os
    import time

    import psycopg

    from sherpa import store, worlds
    from sherpa.ingest import background

    base, summary = dg.part("base"), dg.part("run_summary")
    summary._run_state_cache["keep"] = (1.0, {"last_run_id": 1})
    try:
        names = (base._current_user, base._require_admin, base.build_preview, summary._RUN_STATE_TTL_SEC, store.get_world,
                 store.world_lock, background.submit, worlds.world_dir, psycopg.connect, time.monotonic)
        env = dict(os.environ)
        dg.case_payload("status_cache_reuse_and_expiry")
        dg.case_payload("fn_run_state_cached_concurrent")
        assert (base._current_user, base._require_admin, base.build_preview, summary._RUN_STATE_TTL_SEC, store.get_world,
                store.world_lock, background.submit, worlds.world_dir, psycopg.connect, time.monotonic) == names
        assert dict(os.environ) == env
        assert summary._run_state_cache == {"keep": (1.0, {"last_run_id": 1})}
    finally:
        summary._run_state_cache.pop("keep", None)
