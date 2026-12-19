"""管理者の接続確認でモデル指定を上書きできないことを確かめる。"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from _test_users import register_test_uid
from sherpa import auth, store
from sherpa.api import app


def _sfx() -> str:
    return str(time.time_ns())[-13:]


def _try_init() -> bool:
    try:
        store.init_schema()
        return True
    except Exception as e:
        pytest.skip(f"DB down: {e}")


def _mk_user(uid: str, password: str, role: str = "user") -> None:
    store.upsert_user(uid, email=f"{uid}@testresolve.local", display_name=uid,
                      password_hash=auth.hash_password(password), role=role, status="active")
    register_test_uid(uid)


def _login(uid: str, password: str) -> TestClient:
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/auth/login", json={"username": uid, "password": password})
    assert r.status_code == 200, r.text
    return c


def _admin_client():
    sfx = _sfx()
    uid, pw = f"strsladm{sfx}", f"StrslAdm{sfx}"
    _mk_user(uid, pw, role="admin")
    return _login(uid, pw)


def _clear_system_settings() -> None:
    try:
        with store._connect() as c:
            c.execute("DELETE FROM system_settings")
        store._invalidate_system_settings_cache()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _clean_system_settings(monkeypatch):
    _clear_system_settings()
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    yield
    _clear_system_settings()


@pytest.mark.parametrize("provider", ["openai"])
def test_settings_test_rejects_invalid_cloud_provider_without_probing(monkeypatch, provider):
    """`cloud_provider`（A7）が非空の不正値のとき、非 strict の寛容キー解決で黙って既定
    openai 扱いのキーで実送信しない（課金を伴う接続テストは送信前に strict 検証する）。
    openai は `keys.resolve_api_key(..., strict=True)` を経由し、
    `InvalidCloudProviderConfigError` を honest failure（`ok: False`）へ変換する。"""
    if not _try_init():
        pytest.skip("DB down")
    from sherpa.ingest import graph_extract

    def _boom(*a, **k):
        raise AssertionError(f"不正な cloud_provider なのに {provider} へ実送信してしまった")

    monkeypatch.setattr(graph_extract, "_probe", _boom)
    monkeypatch.setattr("sherpa.store.get_system_settings",
                        lambda: {"cloud_provider": "not-a-real-provider"})
    c = _admin_client()
    resp = c.post("/admin/settings/openai-endpoint-test", json={"provider": provider})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is False
    assert body["provider"] == provider
    assert "cloud_provider" in body["detail"]


@pytest.mark.parametrize("model", [None, "other"])
def test_probe_uses_catalog_not_request_model(monkeypatch, model):
    from sherpa.ingest import graph_extract
    _try_init()
    admin = _admin_client()
    catalog = {"openai": {"chat": {"allowed": ["example-model"], "default": "example-model"}}}
    assert admin.put("/admin/settings", json={"model_catalog": catalog}).status_code == 200
    seen = []
    monkeypatch.setattr(graph_extract, "_probe", lambda cfg, **kw: (seen.append(cfg["model"]) is None, "ok"))
    body = {"provider": "openai", "openai_api_key": "sk-test-sample-only"}
    if model:
        body["openai_model"] = model
    response = admin.post("/admin/settings/openai-endpoint-test", json=body)
    assert response.status_code == 200
    assert seen == ["example-model"]


@pytest.mark.parametrize("provider", ["codex", "ollama", "openai"])
def test_personal_probe_retired(monkeypatch, provider):
    from sherpa.ingest import graph_extract
    _try_init()
    monkeypatch.setattr(graph_extract, "_probe", lambda *a, **k: pytest.fail("通信は禁止"))
    c = _admin_client()
    assert c.post("/settings/test", json={"provider": provider}).status_code == 404
    assert c.get("/workspace/search", params={"q": "example"}).status_code == 404
