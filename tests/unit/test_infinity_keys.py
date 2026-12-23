"""Infinity の接続先ごとの API キー。HTTP の送信・設定と監査の保存先・検索索引だけを差し替える。"""
import copy
import io
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from sherpa import chat_run, infinity_keys, llm, ops_background, ops_checks, store
from sherpa.providers.codex import mcp
from sherpa.routers import ops_admin
from sherpa.routers.extras import ai_registry as ai
from sherpa.store._settings_update import _redact_secret_settings

LOCAL = "http://localhost:11434"
A, B, PLAIN = "https://gpu.internal:7997", "https://gpu.internal:7998", "http://gpu.internal:7999"
MODEL = "demo/shared"
KEY_A, KEY_B, KEY_NEW = "example-key-a", "example-key-b", "example-key-new"
REQUEST = SimpleNamespace(headers={})


def _infinity(name):
    return {"name": name, "kind": "infinity", "models": [ai.Model(name=MODEL, embed=True, rerank=True).model_dump()]}


@pytest.fixture
def env(monkeypatch):
    state = {"ollama_url": LOCAL, "embed_provider": "ollama",
             "ollama_allowlist": ["gpu.internal:7997", "gpu.internal:7998", "gpu.internal:7999"],
             "ai_registry": {"cloud": {"name": "クラウド", "models": []}, LOCAL: {"name": "Ollama", "models": []},
                             A: _infinity("検索用A"), B: _infinity("検索用B"), PLAIN: _infinity("平文")}}
    result = SimpleNamespace(state=state, audits=[], sent=[], before_write=lambda: None,
                             on_audit=lambda action: None, on_send=lambda: None)

    def write(uid, updates, secret_keys=None, expected=None):
        result.before_write()
        if any(state.get(k) != v for k, v in expected.items()):
            raise ai.SettingsChangedError
        result.audits.append({"action": "system_settings.updated", "resource_id": None,
                              "detail": _redact_secret_settings(updates, secret_keys)})
        for key, value in updates.items():
            state.pop(key, None)
            if value is not None:
                state[key] = copy.deepcopy(value)

    def audit(uid, action, kind, resource, detail=None, **kw):
        result.audits.append({"action": action, "resource_id": resource, "detail": copy.deepcopy(detail)})
        result.on_audit(action)

    def send(request, timeout=None):
        result.sent.append((request.full_url, request.get_header("Authorization")))
        result.on_send()
        path, body = request.full_url.rsplit("/", 1)[1], json.loads(request.data or b"{}")
        reply = {"models": lambda: {"data": [{"id": MODEL}]},
                 "embeddings": lambda: {"model": MODEL, "data": [{"index": i, "embedding": [0.1, 0.2]}
                                                                 for i in range(len(body["input"]))]},
                 "rerank": lambda: {"model": MODEL, "results": [{"index": i, "relevance_score": 0.5}
                                                                for i in range(len(body["documents"]))]}}[path]()
        return io.BytesIO(json.dumps(reply).encode())

    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    admin = {"uid": "admin", "role": "admin"}
    monkeypatch.setattr(ai.base, "_current_user", lambda request: admin)
    monkeypatch.setattr(ops_admin, "_current_user", lambda request: admin)
    monkeypatch.setattr(ai, "_indices", lambda s: [])
    for name in ("get_system_settings", "_read_system_settings_fresh"):
        monkeypatch.setattr(store, name, lambda **kw: copy.deepcopy(state))
    monkeypatch.setattr(store, "set_system_settings", write)
    monkeypatch.setattr(store, "list_worlds_db", lambda: [])
    monkeypatch.setattr(store, "audit", audit)
    monkeypatch.setattr(store, "list_audit", lambda action=None, limit=100, **kw: [
        row for row in reversed(result.audits) if row["action"] == action][:limit])
    monkeypatch.setattr(llm, "urlopen_no_redirect", send)
    monkeypatch.setattr(ops_background, "_latest", {})
    monkeypatch.setattr(ops_background.ops_stop, "start", lambda name, task, *args: task(*args))
    return result


def _view():
    return ai.get_ai(REQUEST)


def _put(keys=None, connections=None, revision=None, **kw):
    view = _view()
    body = {"revision": revision or view["revision"], "connections": connections or view["connections"], **kw}
    return ai.register(ai.Registry(**body, **({} if keys is None else {"infinity_keys": keys})), REQUEST)


def _remove(addr, token=None):
    token = token or _view()["removals"][addr]["revision"]
    return ai.remove_connection(ai.Discovery(revision=token, connection=addr, approved=True), REQUEST)


def _check(addr, draft=None):
    return ai.use_model(ai.Choice(purpose="check", connection=addr, model=MODEL, approved=True, draft=draft,
                                  revision=_view()["revision"]), REQUEST)


def _bulk(addr):
    models = [{"connection": addr, "model": MODEL, "use": use} for use in ("embed", "rerank")]
    body = ops_admin.Checks(models=models, revision=_view()["revision"], approved=True)
    return ops_admin.execute(body, REQUEST, background=True)


def _discover(addr):
    return ai.discover(ai.Discovery(revision=_view()["revision"], connection=addr, approved=True), REQUEST)


def _refused(status, call, *args, **kw):
    with pytest.raises(HTTPException) as exc:
        call(*args, **kw)
    assert exc.value.status_code == status
    return str(exc.value.detail)


def test_keys_are_saved_kept_replaced_and_deleted_per_url_without_being_shown(env):
    assert _view()["infinity_key_set"] == []
    _put({B: KEY_B, A: KEY_A})
    view = _view()
    assert view["infinity_key_set"] == [A, B]
    _put()
    _put({A: KEY_NEW})
    assert [infinity_keys.endpoint(env.state, addr).api_key for addr in (A, B)] == [KEY_NEW, KEY_B]
    _put({A: ""})
    assert _view()["infinity_key_set"] == [B] and KEY_NEW not in str(env.state)
    _put({B: ""})
    assert infinity_keys.SETTING not in env.state
    shown = str([view, _view(), env.audits])
    assert not any(key in shown for key in (KEY_A, KEY_B, KEY_NEW))


@pytest.mark.parametrize("addr, key", [
    (PLAIN, KEY_A), (LOCAL, KEY_A), ("cloud", KEY_A), ("https://other.internal:7997", KEY_A), (A + "/", KEY_A),
    (A, "bad key"), (A, "bad\nkey"), (A, " "), (A, "鍵bad"), (A, "bad" * 2000),
])
def test_unusable_key_is_refused_without_saving_or_echo(env, addr, key):
    before = copy.deepcopy(env.state)
    detail = _refused(422, _put, {B: KEY_B, addr: key})
    assert env.state == before and env.audits == []
    assert KEY_A not in detail and "bad" not in detail


def test_key_is_not_silently_dropped_by_partial_saves(env):
    _refused(422, _put, {A: KEY_A}, method_order=[], approved=True)
    _put({A: KEY_A}, templates=[], approved=True)
    assert _view()["infinity_key_set"] == [A]


def test_key_does_not_follow_a_changed_or_removed_url(env):
    _put({A: KEY_A, B: KEY_B})
    rows = _view()["connections"]
    rows[A]["models"] = []
    _put(connections=rows)
    assert _view()["infinity_key_set"] == [A, B]
    moved = "https://gpu.internal:7999"
    del rows[PLAIN]["models"][:]
    _put(connections=rows)
    rows[moved] = rows.pop(A)
    del rows[PLAIN]
    _put(connections=rows)
    assert _view()["infinity_key_set"] == [B] and KEY_A not in str(env.state)
    assert infinity_keys.endpoint(env.state, moved).api_key is None

    assert "API キー" in _view()["removals"][B]["message"]
    _remove(B)
    assert infinity_keys.SETTING not in env.state
    _put(connections={**_view()["connections"], B: _infinity("再登録")})
    assert _view()["infinity_key_set"] == []


def test_concurrent_key_changes_are_refused_and_keep_the_other_admins_key(env):
    _put({A: KEY_A})
    old, token = _view()["revision"], _view()["removals"][A]["revision"]
    _put({A: KEY_B})
    _refused(409, _put, {A: KEY_NEW}, revision=old)
    _refused(409, _remove, A, token)

    def race():
        env.state[infinity_keys.SETTING][A] = {"key": KEY_A, "mark": "other"}

    env.before_write = race
    for call, args in ((_put, ({A: KEY_NEW},)), (_put, ({A: ""},)), (_remove, (A,))):
        env.state[infinity_keys.SETTING][A] = {"key": KEY_B, "mark": "mine"}
        _refused(409, call, *args)
        assert infinity_keys.endpoint(env.state, A).api_key == KEY_A
    env.before_write = lambda: None
    _put({A: KEY_NEW})
    assert infinity_keys.endpoint(env.state, A).api_key == KEY_NEW


def test_list_and_checks_send_each_key_only_to_its_own_url(env):
    _put({A: KEY_A, B: KEY_B})
    env.state["openai_api_key"] = "sample-central-key"
    bearer = {A: f"Bearer {KEY_A}", B: f"Bearer {KEY_B}", PLAIN: None}
    for addr in bearer:
        assert _discover(addr)["ok"]
        assert {row["status"] for row in _check(addr)["results"]} == {"ok"}
    paths = ("/models", "/embeddings", "/rerank")
    assert env.sent == [(addr + path, value) for addr, value in bearer.items() for path in paths]

    env.sent.clear()
    targets = [{k: t[k] for k in ("connection", "model", "use")} for t in ops_admin.checks(REQUEST)["models"]["targets"]]
    body = ops_admin.Checks(models=targets, revision=_view()["revision"], approved=True)
    assert ops_admin.execute(body, REQUEST, background=True).status_code == 202
    assert sorted(env.sent, key=str) == sorted(
        [(addr + path, value) for addr, value in bearer.items() for path in paths[1:]], key=str)
    shown = str([env.audits, ops_background._latest, _view()])
    assert not any(key in shown for key in (KEY_A, KEY_B, "sample-central-key"))


def test_deleted_key_is_not_sent_and_old_results_are_not_reused(env):
    _put({A: KEY_A})
    _check(A)
    assert _view()["checks"] == {A: {MODEL: "ok"}}
    _put({A: KEY_NEW})
    assert _view()["checks"] == {}
    assert ops_checks.history()[0]["settings_changed"] is True
    _put({A: ""})
    env.sent.clear()
    _check(A)
    assert [value for _, value in env.sent] == [None, None]


@pytest.mark.parametrize("check", [
    _check, lambda addr: _check(addr, ai.Model(name=MODEL, embed=True, rerank=True)), _bulk,
], ids=["registered", "draft", "bulk"])
@pytest.mark.parametrize("moment", ["before-first-send", "between-sends"])
@pytest.mark.parametrize("row", [{"key": KEY_NEW, "mark": "other"}, None], ids=["replaced", "deleted"])
def test_key_changed_during_a_check_is_not_sent_or_recorded_as_success(env, check, moment, row):
    _put({A: KEY_A})

    def change():
        env.state.pop(infinity_keys.SETTING, None)
        if row:
            env.state[infinity_keys.SETTING] = {A: row}

    if moment == "between-sends":
        env.on_send, statuses, sent = change, ["ok", "incomplete"], [(A + "/embeddings", f"Bearer {KEY_A}")]
    else:
        env.on_audit, statuses, sent = lambda action: action == "admin.ops.start" and change(), ["incomplete"] * 2, []
    check(A)
    run = [a["detail"] for a in env.audits if a["action"] == "admin.ops.result"][-1]
    assert [r["status"] for r in run["results"]] == statuses and "API キーが変更された" in run["results"][-1]["reason"]
    assert env.sent == sent and _view()["checks"] == {}
    assert not any(key in str(env.audits) for key in (KEY_A, KEY_NEW))

    env.on_send, env.on_audit = lambda: None, lambda action: None
    env.sent.clear()
    check(A)
    assert _view()["checks"] == {A: {MODEL: "ok"}}
    assert [value for _, value in env.sent] == [f"Bearer {KEY_NEW}" if row else None] * 2


@pytest.mark.parametrize("change, status", [("key", 409), ("removed", 409), ("allowlist", 422), ("unreadable", 503)])
def test_model_list_is_not_requested_when_settings_change_after_the_audit(env, monkeypatch, change, status):
    _put({A: KEY_A})
    original = copy.deepcopy(env.state)

    def unreadable(**kw):
        raise ConnectionError("private")

    with monkeypatch.context() as patch:
        def apply(action):
            if action != "infinity_endpoint.models":
                return
            if change == "key":
                env.state[infinity_keys.SETTING] = {A: {"key": KEY_NEW, "mark": "other"}}
            elif change == "removed":
                del env.state["ai_registry"][A]
            elif change == "allowlist":
                env.state["ollama_allowlist"] = []
            else:
                patch.setattr(store, "_read_system_settings_fresh", unreadable)

        env.on_audit = apply
        detail = _refused(status, _discover, A)
        assert env.sent == [] and "private" not in detail and KEY_NEW not in detail

    env.on_audit = lambda action: None
    env.state.update(original)
    assert _discover(A)["ok"] and env.sent == [(A + "/models", f"Bearer {KEY_A}")]


def test_keys_stay_out_of_queued_requests_and_child_processes(env):
    _put({A: KEY_A})
    assert KEY_A in str(env.state)
    queued = chat_run._without_keys(env.state)
    child = mcp._settings_snapshot_env("unused")[store.CHILD_SNAPSHOT_ENV]
    for snapshot in (json.dumps(queued), child):
        assert "ai_registry" in snapshot and KEY_A not in snapshot


@pytest.mark.parametrize("body", [
    {"connections": {}, "infinity_keys": {A: KEY_A}},
    {"revision": "x", "connections": {}, "infinity_keys": {A: [KEY_A]}},
    {"revision": "x", "connections": {}, "infinity_keys": {KEY_A: 1}},
    {"revision": "x", "connections": {A: {"name": "検索用", "models": [], "api_key": KEY_A}}},
])
def test_validation_error_does_not_echo_the_key(body):
    from sherpa.api import app

    client = TestClient(app)
    response = client.put("/admin/ai", json=body)
    assert response.status_code == 422 and response.json()["detail"][0]["msg"]
    assert KEY_A not in response.text
    # ほかの経路の応答の形は変えない
    assert "input" in client.post("/admin/announcements", json={}).json()["detail"][0]
