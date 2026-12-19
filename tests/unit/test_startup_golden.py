"""起動時の処理（`sherpa/api.py` の `_seed_*`・`_warn_*`・掃除）の回帰試験（部品へ分ける前後で、出力が 1 字も変わらないことの網）。

ケースごとに環境変数・一時の利用者領域・偽の DB の応答を決めて関数を呼び、戻り値・例外・DB への文と引数の順・起動したスレッド・
ログ・利用者領域の前後を期待値（`tests/unit/goldens/startup/`）と鍵の並びまで突き合わせる。
期待値の作り直しは `scripts/golden/startup_golden.py --write`、違いの中身は `scripts/golden/startup_golden.py --diff <git-ref>` で見る。
"""
from __future__ import annotations

import pytest

import _startup_golden as sg

pytestmark = pytest.mark.unit


def test_every_case_has_a_golden():
    names = sg.all_cases()
    have = {p.stem for p in sg.GOLDEN_DIR.glob("*.json")}
    missing = [n for n in names if n not in have]
    stale = sorted(have - set(names))
    assert len(names) == len(set(names)), "ケース名が重複している"
    assert not missing and not stale, f"期待値が無い: {missing} / ケースが無い: {stale}（scripts/golden/startup_golden.py --write）"


@pytest.mark.parametrize("name", sg.all_cases())
def test_case_matches_golden(name):
    expected = sg.read_golden(name)
    got = sg.case_payload(name)
    if sg.same(got, expected):
        return
    pytest.fail(f"{name}: 出力が期待値と違う（scripts/golden/startup_golden.py --diff HEAD --case '{name}' で中身を見る）\n"
                + "\n".join(sg.diff_lines(expected, got, name)[:60]))


def test_the_case_runner_restores_what_it_replaces():
    """ケースの実行は、差し替えた外部境界・環境変数・プロセスの状態を元に戻す（ほかの試験へ漏らさない）。"""
    import os
    import secrets
    import threading
    import time
    from pathlib import Path

    import psycopg

    from sherpa import api, llm, runtime_deps, store
    from sherpa.store import db as store_db

    def names():
        return (psycopg.connect, store_db._inited, store_db._PG_POOL, store.get_system_settings, time.time,
                time.monotonic, secrets.token_bytes, threading.Thread.start, Path.iterdir, runtime_deps._USERS_DIR,
                api._USERS_DIR, api._auth_startup_audited, llm.openai_endpoint_seed_blocked_reason())

    before = names()
    env = dict(os.environ)
    sg.case_payload("auth_bootstrap_creates_admin")
    sg.case_payload("seed_openai_invalid_blocks")
    sg.case_payload("maintenance_each_raises")
    assert names() == before
    assert dict(os.environ) == env
