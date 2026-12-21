"""運用アシスタントの送信許可を管理者 API から保存し、Codex 起動の境界で確認する。"""
from __future__ import annotations

import json
import secrets
import subprocess
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from sherpa import chat_methods, external_send_review, llm, ops_approval, ops_assistant, store
from sherpa.api import app
from sherpa.store import external_send

_LOCAL = "http://localhost:11439"
_AZURE = "https://sample.example.com/openai/v1"
_AI = "/admin/ai"
_GRANT = ops_approval.APPROVAL_KEY
_SECRET = frozenset({"openai_api_key", "ai_registry", "ops_model", _GRANT})


def _login(factory, role):
    password = secrets.token_hex(16)
    uid = factory("ops" + uuid4().hex[:12], password, role=role)
    client = TestClient(app)
    assert client.post("/auth/login", json={"username": uid, "password": password}).status_code == 200
    return client, uid


@pytest.fixture
def setup(user_factory, monkeypatch):
    client, uid = _login(user_factory, "admin")
    before = store.get_system_settings()
    model = dict(name="review", chat=True, audience="admin", label="管理用")
    settings = {
        "ops_model": None, _GRANT: None, "codex_default_model_provider": "ollama",
        "openai_endpoint_kind": "openai", "openai_base_url": None,
        "openai_api_version": None, "openai_auth_header": None, "openai_api_key": secrets.token_hex(24),
        "cloud_provider": "openai", "user_api_keys_allowed": False,
        external_send.KEY: {"state": external_send.PENDING, "routes": list(external_send.ROUTES)},
        "ai_registry": {
            "cloud": {"name": "クラウド", "models": [model, {**model, "name": "next", "label": "別モデル"}]},
            _LOCAL: {"name": "ローカル", "models": [{**model, "label": "内部用"}]},
        },
    }
    calls = []
    run = subprocess.run

    def fake(argv, *args, **kwargs):
        if not isinstance(argv, list) or argv[:2] != ["codex", "exec"]:
            return run(argv, *args, **kwargs)
        calls.append(argv[argv.index("-m") + 1])
        Path(argv[argv.index("-o") + 1]).write_text(json.dumps({"answer": "記録を確認しました"}))

    monkeypatch.setattr(subprocess, "run", fake)
    store.set_system_settings(uid, dict(settings), secret_keys=_SECRET)
    try:
        yield client, uid, calls
    finally:
        store.set_system_settings(uid, {k: before.get(k) for k in settings}, secret_keys=_SECRET)


def _use(client, purpose, addr="cloud", model="review", *, approved=True, revision=None):
    if purpose in {"ops_revoke", "ops_reset"}:
        addr = model = ""
    body = dict(revision=revision or client.get(_AI).json()["revision"],
                connection=addr, model=model, purpose=purpose, approved=approved)
    return client.post(_AI + "/use", json=body)


@pytest.mark.parametrize("kind", ["openai", "azure"])
def test_grant_is_only_for_the_selected_investigation_target(setup, kind):
    client, uid, calls = setup
    if kind == "azure":
        store.set_system_settings(uid, {"openai_endpoint_kind": kind, "openai_base_url": _AZURE,
                                        "openai_api_key": secrets.token_hex(24)}, secret_keys=_SECRET)
    before = store.get_system_settings()
    assert _use(client, "ops").status_code == 422
    assert _use(client, "ops_approve", approved=False).status_code == 422
    assert _use(client, "ops_approve").status_code == 200
    current = store.get_system_settings()
    assert current[_GRANT]["binding"] == current["ops_model"] == chat_methods.binding(current, "cloud", "review")
    assert current[_GRANT]["approved_by"] == uid
    assert datetime.fromisoformat(current[_GRANT]["approved_at"]).tzinfo is not None
    assert {k: v for k, v in current.items() if k not in ("ops_model", _GRANT)} == before
    assert external_send_review.state(current)["state"] == external_send.PENDING
    assert current["user_api_keys_allowed"] is False
    data = client.get(_AI).json()
    assert data["ops_status"]["approved"] and data["ops_status"]["available"]
    assert data["ops_active"]["kind"] == kind
    target = data["ops_active"]["target"]
    response = client.post("/admin/investigations", json={"question": "利用状況を確認", "target": target})
    assert response.status_code == 200 and calls == ["review"]
    path = f"/admin/investigations/{response.json()['id']}"
    record = client.get(path).json()
    assert _use(client, "ops_revoke").status_code == 200
    assert _use(client, "ops_approve", revision=data["revision"]).status_code == 409
    denied = client.get(_AI).json()
    assert denied["ops_model"] == ["cloud", "review"]
    assert not denied["ops_active"] and "未承認" in denied["ops_status"]["reason"]
    assert client.post("/admin/investigations", json={"question": "続き", "target": target}).status_code == 409
    assert client.get(path).json()["turns"] == record["turns"]
    assert calls == ["review"]


def test_legacy_cloud_choice_and_system_default_require_separate_approval(setup, user_factory):
    client, uid, calls = setup
    member, _ = _login(user_factory, "user")
    store.set_system_settings(uid, {"codex_default_model_provider": "openai",
                                    external_send.KEY: {"state": external_send.APPROVED, "routes": list(external_send.ROUTES)}})
    assert not client.get(_AI).json()["ops_active"]
    bound = chat_methods.binding(store.get_system_settings(), "cloud", "review")
    store.set_system_settings(uid, {"ops_model": bound}, secret_keys=_SECRET)
    old = client.get(_AI).json()
    assert old["ops_model"] == ["cloud", "review"] and not old["ops_active"]
    for action in ("ops_approve", "ops_revoke", "ops_reset"):
        assert _use(member, action, revision=old["revision"]).status_code == 403
    assert _use(client, "ops_approve").status_code == 200
    assert client.get(_AI).json()["ops_active"]["kind"] == "openai"
    assert _use(client, "ops", _LOCAL).status_code == 200
    local = client.get(_AI).json()
    assert local["ops_active"]["kind"] == "ollama" and not local["ops_status"]["external"]
    assert _GRANT not in store.get_system_settings()
    assert _use(client, "ops_reset").status_code == 200
    assert not client.get(_AI).json()["ops_active"] and not calls


def test_execution_rechecks_latest_approval_before_sending(setup):
    client, uid, calls = setup
    assert _use(client, "ops_approve").status_code == 200
    initial = store.get_system_settings()
    target = ops_assistant.destination(initial)["target"]
    assert _use(client, "ops", model="next").status_code == 422
    assert _use(client, "ops_approve", model="next").status_code == 200
    with pytest.raises(HTTPException):
        ops_assistant.ask(initial, target, {})
    changed = store.get_system_settings()
    assert changed[_GRANT]["binding"]["model"] == "next"
    with pytest.raises(HTTPException):
        ops_assistant.destination({**changed, _GRANT: initial[_GRANT]})
    changed_target = ops_assistant.destination(changed)["target"]
    store.set_system_settings(uid, {"openai_endpoint_kind": "azure", "openai_base_url": _AZURE,
                                    "openai_api_key": secrets.token_hex(24)}, secret_keys=_SECRET)
    with pytest.raises(HTTPException):
        ops_assistant.ask(changed, changed_target, {})
    assert not client.get(_AI).json()["ops_active"] and not calls


def test_model_registration_cannot_be_removed_and_reused_with_old_approval(setup):
    client, uid, calls = setup
    assert _use(client, "ops_approve").status_code == 200
    state = client.get(_AI).json()
    registry = state["connections"]
    old = registry["cloud"]["models"].pop(0)
    result = client.put(_AI, json=dict(revision=state["revision"], connections=registry, approved=True))
    assert result.status_code == 409 and "運用アシスタント" in result.text
    store.set_system_settings(uid, {"ai_registry": registry}, secret_keys=_SECRET)
    registry["cloud"]["models"].append(old)
    store.set_system_settings(uid, {"ai_registry": registry}, secret_keys=_SECRET)
    assert _GRANT not in store.get_system_settings()
    assert not client.get(_AI).json()["ops_active"] and not calls


def test_reapproval_cannot_transfer_an_investigation_to_a_changed_endpoint(setup):
    client, uid, calls = setup
    store.set_system_settings(uid, {"openai_endpoint_kind": "azure", "openai_base_url": _AZURE,
                                    "openai_api_key": secrets.token_hex(24)}, secret_keys=_SECRET)
    assert _use(client, "ops_approve").status_code == 200
    old = client.get(_AI).json()["ops_active"]["target"]
    response = client.post("/admin/investigations", json={"question": "稼働状況", "target": old})
    assert response.status_code == 200
    path = f"/admin/investigations/{response.json()['id']}"
    record = client.get(path).json()
    store.set_system_settings(uid, {"openai_api_version": "sample-version"})
    assert _use(client, "ops_approve").status_code == 200
    target = client.get(_AI).json()["ops_active"]["target"]
    assert old != target
    body = dict(question="続き", target=target, investigation=record["id"], revision=record["revision"])
    assert client.post("/admin/investigations", json=body).status_code == 409
    assert client.get(path).json()["turns"] == record["turns"]
    assert calls == ["review"]


def test_approval_cannot_override_system_wide_prohibition(setup):
    client, _, calls = setup
    assert _use(client, "ops_approve").status_code == 200
    settings = store.get_system_settings()
    target = ops_assistant.destination(settings)["target"]
    previous = llm.openai_endpoint_seed_blocked_reason()
    llm.set_openai_endpoint_seed_blocked("test")
    try:
        with pytest.raises(HTTPException):
            ops_assistant.ask(settings, target, {})
        assert not client.get(_AI).json()["ops_status"]["available"]
        assert _use(client, "ops_approve").status_code == 409
        assert _use(client, "ops", _LOCAL).status_code == 200
        assert not calls
    finally:
        llm.set_openai_endpoint_seed_blocked(previous)


def test_target_round_trip_expires_grant_and_audits_without_sensitive_values(setup):
    client, uid, calls = setup
    assert _use(client, "ops_approve").status_code == 200
    saved = store.get_system_settings()
    bound = saved["ops_model"]
    assert store.list_audit(actor=uid, action="admin.ops.approved", limit=1)
    store.set_system_settings(uid, {"openai_auth_header": "bearer"})
    assert store.get_system_settings()[_GRANT] == saved[_GRANT]
    store.set_system_settings(uid, {"openai_api_version": "sample-version"})
    store.set_system_settings(uid, {"openai_api_version": None})
    current = store.get_system_settings()
    assert _GRANT not in current and current["ops_model"] == bound
    assert not client.get(_AI).json()["ops_status"]["available"]
    removed = store.list_audit(actor=uid, action="admin.ops.revoked", limit=1)[0]
    assert removed["detail"]["previous"] and saved["openai_api_key"] not in str(removed)
    assert _use(client, "ops_approve").status_code == 200
    store.set_system_settings(uid, {"openai_endpoint_kind": "azure", "openai_base_url": _AZURE,
                                    "openai_api_key": secrets.token_hex(24)}, secret_keys=_SECRET)
    store.set_system_settings(uid, {"openai_endpoint_kind": "openai", "openai_base_url": None,
                                    "openai_api_key": saved["openai_api_key"]}, secret_keys=_SECRET)
    assert _GRANT not in store.get_system_settings()
    assert _use(client, "ops_approve").status_code == 200
    assert _use(client, "ops_revoke").status_code == 200
    assert not calls
    events = store.list_audit(actor=uid, action="admin.ops.revoked")
    assert len(events) == 3 and all(row["detail"]["change"] == "revoked" for row in events)
    assert saved["openai_api_key"] not in str(store.list_audit(actor=uid))
