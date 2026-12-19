"""受付から実行へ渡す依頼の中身（`chat_run.turn_request`）の試験。鍵の値を入れないこと・実行の側が鍵を読み直すこと・
JSON にできない値が混ざった受付は実行を起こす前に止まること。
"""
from __future__ import annotations

import json
import time
import uuid

import pytest
from _world_setup import TEST_WORLD_ID

V = TEST_WORLD_ID


@pytest.fixture(autouse=True)
def _compat_mode(monkeypatch):
    """ログインせず直接叩く（compat モード＝合成 admin）。"""
    monkeypatch.setenv("SHERPA_AUTH_DISABLED", "1")


def _client():
    from fastapi.testclient import TestClient
    from sherpa.api import app
    return TestClient(app)


def _wait_turn_done(turn_id, timeout=5.0):
    from sherpa import chat_turns
    deadline = time.time() + timeout
    while time.time() < deadline:
        rec = chat_turns.get_turn(turn_id)
        if rec is None or rec.done:
            return
        time.sleep(0.02)
    raise AssertionError(f"turn {turn_id} が時間内に完了しなかった")


@pytest.fixture
def keys_set():
    """使い捨ての試験 DB で、利用者（admin）の個人の鍵と中央の鍵を作り物の値にし、終わったら元へ戻す。"""
    from sherpa import store
    before = store.get_system_settings()
    prev = {k: before.get(k) for k in ("openai_api_key", "personal_api_keys_allowed")}
    store.update_settings("admin")
    with store._connect() as c:
        prev_user = c.execute("SELECT openai_api_key FROM user_settings WHERE user_id='admin'").fetchone()["openai_api_key"]
    user_key, central_key = f"fake-user-key-{uuid.uuid4().hex}", f"fake-central-key-{uuid.uuid4().hex}"
    store.set_system_settings("admin", {"personal_api_keys_allowed": True, "openai_api_key": central_key},
                              secret_keys=frozenset({"openai_api_key"}))
    with store._connect() as c:
        c.execute("UPDATE user_settings SET openai_api_key=%s WHERE user_id='admin'", (user_key,))
    try:
        yield user_key, central_key
    finally:
        with store._connect() as c:
            c.execute("UPDATE user_settings SET openai_api_key=%s WHERE user_id='admin'", (prev_user,))
        store.set_system_settings("admin", prev, secret_keys=frozenset({"openai_api_key"}))


def _record_requests(monkeypatch):
    from sherpa import chat_run
    seen: list = []
    real = chat_run.run_fn_factory_from_request

    def _spy(request):
        seen.append(request)
        return real(request)
    monkeypatch.setattr(chat_run, "run_fn_factory_from_request", _spy)
    return seen


def _record_execution_brain(monkeypatch):
    """実行の側で頭脳を作る関数が受け取った設定を記録し、何もしない頭脳を返す。"""
    from sherpa import chat_service
    seen: list = []

    class _Quiet:
        def run(self, ctx):
            return iter(())

    def _make(settings, system_settings=None, **kw):
        seen.append((settings, system_settings))
        return _Quiet()
    monkeypatch.setattr(chat_service, "get_provider", _make)
    return seen


def test_turn_request_carries_no_key_values(monkeypatch, keys_set):
    user_key, central_key = keys_set
    requests = _record_requests(monkeypatch)
    _record_execution_brain(monkeypatch)
    r = _client().post("/chat/turns", json={"message": "鍵の確かめ", "world": V, "scope_all": True})
    assert r.status_code == 200, r.text
    _wait_turn_done(r.json()["turn_id"])
    assert len(requests) == 1
    text = json.dumps(requests[0], ensure_ascii=False)
    assert user_key not in text and central_key not in text
    assert "openai_api_key" not in requests[0]["settings"] and "openai_api_key" not in requests[0]["sys_settings"]


def test_turn_with_keys_reaches_brain_with_reread_keys(monkeypatch, keys_set):
    user_key, central_key = keys_set
    brains = _record_execution_brain(monkeypatch)
    r = _client().post("/chat/turns", json={"message": "鍵の読み直し", "world": V, "scope_all": True})
    assert r.status_code == 200, r.text
    _wait_turn_done(r.json()["turn_id"])
    assert len(brains) == 1
    settings, sys_settings = brains[0]
    assert settings["legacy_openai_key"] is True and user_key not in settings.values()
    assert sys_settings["openai_api_key"] == central_key


def test_turn_request_not_json_fails_before_reservation(monkeypatch):
    from sherpa import store

    def _count(table):
        with store._connect() as c:
            return c.execute(f"SELECT count(*) AS n FROM {table} WHERE user_id='admin'").fetchone()["n"]
    real = store.get_settings
    monkeypatch.setattr(store, "get_settings", lambda uid: {**real(uid), "not_json": {1, 2}})
    runs, convs = _count("chat_turn_runs"), _count("conversations")
    with pytest.raises(TypeError):
        _client().post("/chat/turns", json={"message": "JSON にできない", "world": V, "scope_all": True})
    assert _count("chat_turn_runs") == runs
    assert _count("conversations") == convs
