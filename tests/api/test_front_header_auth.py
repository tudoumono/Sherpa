"""前段のヘッダーで本人を決める形（`SHERPA_AUTH_MODE=front_header`）の API の契約。要 Postgres。"""
from __future__ import annotations

import io
import secrets
import threading
import uuid

import pytest
from _test_users import register_test_uid
from fastapi.testclient import TestClient

from sherpa import api, auth, model_catalog, store
from sherpa.api import app


@pytest.fixture(autouse=True)
def _db():
    try:
        store.init_schema()
    except Exception as e:
        pytest.skip(f"DB down: {e}")


@pytest.fixture
def client():
    return TestClient(app, raise_server_exceptions=True)


@pytest.fixture
def secret(monkeypatch):
    value = secrets.token_urlsafe(24)
    monkeypatch.delenv("SHERPA_AUTH_DISABLED", raising=False)
    monkeypatch.setenv("SHERPA_AUTH_MODE", "front_header")
    monkeypatch.setenv("SHERPA_AUTH_FRONT_SECRET", value)
    return value


def _new_uid() -> str:
    uid = str(uuid.uuid4())
    register_test_uid(uid)
    return uid


def _headers(secret: str, uid: str | None, *, org: str | None = None, **extra) -> dict:
    h = {"authorization": f"Bearer {secret}", "x-slouch-org-id": org or str(uuid.uuid4())}
    if uid is not None:
        h["x-slouch-user-id"] = uid
    h.update(extra)
    return h


def _user_rows(uid: str) -> list:
    with store._connect() as c:
        return c.execute("SELECT id, uid, role, status, password_hash, must_change_password FROM users "
                         "WHERE uid=%s", (uid,)).fetchall()


def test_missing_or_wrong_secret_is_401(client, secret):
    uid = _new_uid()
    h = _headers(secret, uid)
    del h["authorization"]
    assert client.get("/conversations", headers=h).status_code == 401
    h["authorization"] = "Bearer " + secrets.token_urlsafe(24)
    assert client.get("/conversations", headers=h).status_code == 401
    h["authorization"] = secret
    assert client.get("/conversations", headers=h).status_code == 401
    assert _user_rows(uid) == []


def test_cookie_session_alone_is_not_a_user(client, monkeypatch):
    uid = f"fhc{uuid.uuid4().hex[:12]}"
    pw = "pw-" + secrets.token_urlsafe(12)
    store.upsert_user(uid, email=f"{uid}@ex.local", display_name=uid, password_hash=auth.hash_password(pw),
                      role="user", status="active")
    register_test_uid(uid)
    monkeypatch.delenv("SHERPA_AUTH_MODE", raising=False)
    monkeypatch.delenv("SHERPA_AUTH_DISABLED", raising=False)
    assert client.post("/auth/login", json={"username": uid, "password": pw}).status_code == 200
    assert client.get("/conversations").status_code == 200

    value = secrets.token_urlsafe(24)
    monkeypatch.setenv("SHERPA_AUTH_MODE", "front_header")
    monkeypatch.setenv("SHERPA_AUTH_FRONT_SECRET", value)
    assert client.cookies
    assert client.get("/conversations").status_code == 401
    assert client.get("/conversations", headers={"authorization": f"Bearer {value}"}).status_code == 401
    assert client.get("/workspace/files").status_code == 401


def test_user_cannot_read_or_delete_another_users_conversation(client, secret):
    a, b = _new_uid(), _new_uid()
    store.ensure_passwordless_user(b)
    cid = store.create_conversation(user_id=b, world="v1", title="b-only")["id"]
    ha = _headers(secret, a)
    assert client.get(f"/conversations/{cid}", headers=ha).status_code == 404
    assert client.delete(f"/conversations/{cid}", headers=ha).status_code == 404
    listed = client.get("/conversations", headers=ha)
    assert listed.status_code == 200
    assert cid not in [c["id"] for c in listed.json()]
    with store._connect() as c:
        row = c.execute("SELECT user_id FROM conversations WHERE id=%s", (cid,)).fetchone()
    assert row == {"user_id": b}
    assert client.get(f"/conversations/{cid}", headers=_headers(secret, b)).status_code == 200


@pytest.mark.parametrize("path", ["/admin/audit", "/admin/usage/stats", "/admin/settings"])
def test_org_admin_header_does_not_open_admin_routes(client, secret, path):
    h = _headers(secret, _new_uid(), **{"x-slouch-org-admin": "true"})
    assert client.get(path, headers=h).status_code == 403


def test_ids_must_be_uuid_and_uppercase_is_the_same_user(client, secret):
    uid = _new_uid()
    assert client.get("/workspace/files", headers=_headers(secret, None)).status_code == 401
    assert client.get("/workspace/files", headers=_headers(secret, "not-a-uuid")).status_code == 401
    assert client.get("/workspace/files", headers=_headers(secret, uid.replace("-", ""))).status_code == 401
    h = _headers(secret, uid)
    del h["x-slouch-org-id"]
    assert client.get("/workspace/files", headers=h).status_code == 401
    assert client.get("/workspace/files", headers=_headers(secret, uid, org="org")).status_code == 401
    assert _user_rows(uid) == []

    up = client.post("/workspace/files", headers=_headers(secret, uid.upper()),
                     files={"file": ("note.txt", io.BytesIO(b"front header upper"), "text/plain")})
    assert up.status_code == 200, up.text
    listed = client.get("/workspace/files", headers=_headers(secret, uid))
    assert listed.status_code == 200
    assert [f["id"] for f in listed.json()["files"]] == [up.json()["id"]]
    assert [r["uid"] for r in _user_rows(uid)] == [uid]
    assert _user_rows(uid.upper()) == []


def test_new_user_can_upload_and_cannot_log_in_with_cookie(client, secret, monkeypatch):
    uid = _new_uid()
    assert _user_rows(uid) == []
    up = client.post("/workspace/files", headers=_headers(secret, uid),
                     files={"file": ("memo.txt", io.BytesIO(b"first upload"), "text/plain")})
    assert up.status_code == 200, up.text
    rows = _user_rows(uid)
    assert len(rows) == 1
    assert rows[0]["password_hash"] is None
    assert (rows[0]["role"], rows[0]["status"], rows[0]["must_change_password"]) == ("user", "active", False)

    monkeypatch.delenv("SHERPA_AUTH_MODE")
    for pw in ("", "x", "password"):
        r = client.post("/auth/login", json={"username": uid, "password": pw})
        assert r.status_code in (401, 422), r.text
    assert not client.cookies


def test_existing_row_keeps_role_status_and_password(client, secret):
    uid = _new_uid()
    ph = auth.hash_password("pw-" + secrets.token_urlsafe(12))
    store.upsert_user(uid, email=f"{uid}@ex.local", display_name="pre", password_hash=ph,
                      role="admin", status="active", must_change_password=True)
    before = _user_rows(uid)
    h = _headers(secret, uid)
    assert client.get("/workspace/files", headers=h).status_code == 200
    assert client.get("/admin/audit", headers=h).status_code == 403
    assert _user_rows(uid) == before
    assert before[0]["role"] == "admin" and before[0]["password_hash"] == ph


def test_ensure_row_twice_and_concurrently_keeps_one_row():
    existing = _new_uid()
    store.upsert_user(existing, display_name="pre", role="user", status="disabled")
    before = _user_rows(existing)
    store.ensure_passwordless_user(existing)
    store.ensure_passwordless_user(existing)
    assert _user_rows(existing) == before

    fresh = _new_uid()
    barrier = threading.Barrier(2)
    errors: list = []

    def _call():
        try:
            barrier.wait(timeout=10)
            store.ensure_passwordless_user(fresh)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=_call) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert errors == []
    store.ensure_passwordless_user(fresh)
    assert len(_user_rows(fresh)) == 1


def test_app_does_not_start_without_secret(monkeypatch):
    monkeypatch.setenv("SHERPA_AUTH_MODE", "front_header")
    monkeypatch.delenv("SHERPA_AUTH_FRONT_SECRET", raising=False)
    monkeypatch.setattr(store, "init_schema", lambda: None)
    for name in ("_seed_settings_from_env", "_seed_ollama_url_from_env", "_seed_openai_endpoint_from_env",
                 "_seed_depth_profile_from_env", "_seed_screen_settings_from_env", "_seed_user_agent_from_env",
                 "_seed_vlm_ollama_url_from_env", "_purge_personal_keys_if_disabled_on_startup",
                 "_warn_change_me_placeholders"):
        monkeypatch.setattr(api, name, lambda *_a: None)
    monkeypatch.setattr(model_catalog, "seed_catalog_once", lambda *_a: None)
    bootstrapped: list = []
    monkeypatch.setattr(api, "_auth_bootstrap_on_startup", lambda: bootstrapped.append(True))
    with pytest.raises(RuntimeError, match="SHERPA_AUTH_FRONT_SECRET"), TestClient(app):
        pass
    assert bootstrapped == []
