"""システム系の追加エンドポイント（`sherpa/routers/extras/`）の回帰試験（部品へ分ける前後で、出力が 1 字も変わらないことの網）。

合成の設定と外の世界の応答のケースごとに、応答の状態コードと本文の生の文字列・外部境界の呼ばれた順と引数・ログ、
それとルートの並びを期待値（`tests/unit/goldens/system_extras/`）と突き合わせる。
期待値の作り直しは `scripts/golden/system_extras_golden.py --write`、違いの中身は `scripts/golden/system_extras_golden.py --diff <git-ref>` で見る。
"""
from __future__ import annotations

import functools

import pytest

import _system_extras_golden as dg

pytestmark = pytest.mark.unit


@functools.cache
def _golden() -> dict:
    return dg.read_golden()


def test_every_case_has_a_golden():
    expected = _golden()
    names = dg.all_cases()
    missing = [n for n in names if n not in expected]
    stale = sorted(n for n in expected if n not in names)
    assert not missing and not stale, f"期待値が無い: {missing} / ケースが無い: {stale}（scripts/golden/system_extras_golden.py --write）"


@pytest.mark.parametrize("name", dg.all_cases())
def test_case_matches_golden(name):
    expected = _golden()[name]
    got = dg.case_payload(name)
    if got == expected:
        return
    pytest.fail(f"{name}: 出力が期待値と違う（scripts/golden/system_extras_golden.py --diff HEAD --case '{name}' で中身を見る）\n"
                + "\n".join(dg.diff_lines(expected, got, name)[:60]))


def test_the_case_runner_restores_what_it_replaces():
    """ケースの実行は、差し替えた外部境界・部品の名前・環境変数を元に戻す（ほかの試験へ漏らさない）。"""
    import os
    import secrets

    import psycopg

    from sherpa import health, llm, store
    from sherpa.ext import audit

    base, probes = dg.part("base"), dg.part("probes")
    names = (base._current_user, base._require_admin, store.get_system_settings, store.audit, health.summary,
             llm._NO_REDIRECT_OPENER, audit.start_audit, secrets.token_urlsafe, psycopg.connect,
             probes._ENDPOINT_TEST_TIMEOUT_S)
    env = dict(os.environ)
    dg.case_payload("ol_no_time_left")
    dg.case_payload("put_save_fails_500")
    assert (base._current_user, base._require_admin, store.get_system_settings, store.audit, health.summary,
            llm._NO_REDIRECT_OPENER, audit.start_audit, secrets.token_urlsafe, psycopg.connect,
            probes._ENDPOINT_TEST_TIMEOUT_S) == names
    assert dict(os.environ) == env
