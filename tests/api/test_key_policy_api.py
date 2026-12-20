"""発行上限、影響確認と再発行。"""
import uuid

from test_ext_api import (  # noqa: F401
    _ADMIN_KEYS,
    _SELF_KEYS,
    _as_admin,
    _audit_writer_running,
    _db,
    _list_row,
    client,
)

from sherpa import store
from sherpa.ext.auth import _hash_key


def _policy(allowed, permissions):
    return {"user_api_keys_allowed": allowed, "user_api_keys_permissions": permissions}


def _preview(settings):
    result = client.post(f"{_ADMIN_KEYS}/impact", json=settings)
    assert result.status_code == 200
    return result.json()["impact_token"]


def _save(settings, token=None):
    return client.put("/admin/settings", json={**settings, "impact_token": token}).status_code


def _create(route, permissions):
    result = client.post(route, json={"label": "sample", "permissions": permissions})
    assert result.status_code == 200
    return result.json()


def test_rotation_is_atomic_and_rejects_replay():
    with _as_admin():
        original = str(uuid.uuid4())
        created = client.post(_ADMIN_KEYS, json={
            "label": "sample", "permissions": ["search"], "client_op_id": original}).json()
        key_id = created["id"]
        url = f"{_ADMIN_KEYS}/{key_id}/rotate"
        body = {"revision": 0, "client_op_id": str(uuid.uuid4())}
        result = client.post(url, json=body)
        assert result.status_code == 200
        recovered = client.post(f"{_ADMIN_KEYS}/recover", json={"client_op_id": original})
        assert recovered.status_code == 200 and not recovered.json()["found"]
        assert store.api_key_by_hash(_hash_key(created["key"])) is None
        assert store.api_key_by_hash(_hash_key(result.json()["key"]))["id"] == key_id
        assert client.post(url, json=body).status_code == 409
        item = _list_row(_ADMIN_KEYS, key_id)
        assert item["revision"] == 1 and "key" not in item
        assert client.delete(f"{_ADMIN_KEYS}/{key_id}").status_code == 200
        assert client.post(url, json=dict(body, revision=1, client_op_id=str(uuid.uuid4()))).status_code == 409


def test_policy_rejects_stale_confirmation_and_never_restores():
    with _as_admin():
        initial = _policy(True, ["search", "doc"])
        reduced = _policy(True, ["search"])
        off = _policy(False, [])
        assert _save(initial, _preview(initial)) == 200
        try:
            admin = _create(_ADMIN_KEYS, ["doc"])
            user = _create(_SELF_KEYS, ["search", "doc"])
            token = _preview(reduced)
            _create(_SELF_KEYS, ["doc"])
            assert _save(reduced, token) == 409
            assert _save(reduced) == 409
            assert _save(reduced, _preview(reduced)) == 200
            assert client.post(_SELF_KEYS, json={"label": "sample", "permissions": ["doc"]}).status_code == 403
            assert _save(initial, _preview(initial)) == 200
            assert _list_row(_SELF_KEYS, user["id"])["permissions"] == ["search"]
            assert _save(off, _preview(off)) == 200
            assert _save(initial, _preview(initial)) == 200
            assert _list_row(_SELF_KEYS, user["id"])["revoked_at"]
            assert _list_row(_ADMIN_KEYS, admin["id"])["permissions"] == ["doc"]
            assert client.delete(f"{_ADMIN_KEYS}/{admin['id']}").status_code == 200
        finally:
            assert _save(off, _preview(off)) == 200


def test_search_key_cannot_download_or_use_job_routes():
    with _as_admin():
        created = _create(_ADMIN_KEYS, ["search"])
    headers = {"X-API-Key": created["key"]}
    for method, path in [
        ("GET", "doc?world=v1&path=file.md"), ("POST", "convert"),
        ("POST", "codex/jobs"), ("GET", "codex/jobs/other"),
        ("GET", "codex/jobs/other/result"), ("POST", "codex/jobs/other/cancel")
    ]:
        assert client.request(method, "/ext/v1/" + path, headers=headers).status_code == 403
    for path in ("keys", "admin/keys", "keys/docs", "keys/openapi.json"):
        assert client.get("/ext/v1/" + path, headers=headers).status_code == 401
    assert client.get("/ui/integrations.html", headers=headers).status_code == 401


def test_browser_schema_is_gated_and_external_only():
    with _as_admin():
        off, on = _policy(False, []), _policy(True, ["convert"])
        assert _save(off, _preview(off)) == 200
        paths = ["/ui/integrations.html", "/ext/v1/keys/docs", "/ext/v1/keys/openapi.json"]
        for path in paths:
            assert client.get(path).status_code == 403
        assert _save(on, _preview(on)) == 200
        try:
            for path in paths:
                assert client.get(path).status_code == 200
            doc = client.get(paths[-1]).json()
            assert set(doc["paths"]) == {
                "/ext/v1/convert", "/ext/v1/search", "/ext/v1/capabilities", "/ext/v1/doc",
                "/ext/v1/methods", "/ext/v1/folders", "/ext/v1/doc/status", "/ext/v1/changes",
                "/ext/v1/codex/jobs", "/ext/v1/codex/jobs/{job_id}",
                "/ext/v1/codex/jobs/{job_id}/result", "/ext/v1/codex/jobs/{job_id}/cancel",
            }
            assert doc["paths"]["/ext/v1/methods"]["get"]["x-required-permission"] == "codex"
            for path, method in [("folders", "get"), ("doc/status", "post"), ("changes", "post")]:
                assert doc["paths"]["/ext/v1/" + path][method]["x-required-permission"] == "doc"
            assert not any("/keys" in p or "/admin" in p for p in doc["paths"])
            assert doc["paths"]["/ext/v1/doc"]["get"]["x-required-permission"] == "doc"
        finally:
            assert _save(off, _preview(off)) == 200


def test_legacy_migration_keeps_identity_and_rejects_repeated_assignment():
    with _as_admin():
        initial = _policy(True, ["search"])
        off = _policy(False, [])
        assert _save(initial, _preview(initial)) == 200
        try:
            for route in (_ADMIN_KEYS, _SELF_KEYS):
                created = _create(route, ["search"])
                key_id = created["id"]
                with store._connect() as conn:
                    conn.execute("UPDATE api_keys SET permissions=NULL WHERE id=%s", (key_id,))
                url = f"{_ADMIN_KEYS}/{key_id}/migrate"
                before = _list_row(_ADMIN_KEYS, key_id)
                assert before["permissions"] is None and not before["can_rotate"]
                body = {"permissions": ["doc"], "revision": before["revision"]}
                if route == _SELF_KEYS:
                    assert client.post(url, json=body).status_code == 409
                    body["permissions"] = ["search"]
                assert client.post(url, json=dict(body, revision=10)).status_code == 409
                assert client.post(url, json=body).status_code == 200
                after = _list_row(_ADMIN_KEYS, key_id)
                assert after["permissions"] == body["permissions"]
                assert client.post(url, json=dict(body, revision=after["revision"])).status_code == 409
                assert store.api_key_by_hash(_hash_key(created["key"]))["id"] == key_id
                for field in ("key_prefix", "owner_uid", "daily_quota", "expires_at", "call_count", "webhook"):
                    assert before[field] == after[field]
        finally:
            assert _save(off, _preview(off)) == 200


def test_migration_excludes_revoked_and_expired_keys():
    with _as_admin():
        for field in ("revoked_at", "expires_at"):
            key_id = _create(_ADMIN_KEYS, ["search"])["id"]
            with store._connect() as conn:
                conn.execute(f"UPDATE api_keys SET permissions=NULL,{field}=now() WHERE id=%s", (key_id,))
            result = client.post(f"{_ADMIN_KEYS}/{key_id}/migrate", json={"revision": 0, "permissions": ["doc"]})
            assert result.status_code == 409
            assert _list_row(_ADMIN_KEYS, key_id)["permissions"] is None


def test_upgrade_counts_pending_keys_before_and_after_schema_change():
    from scripts.upgrade_parts import send

    with store._connect() as conn:
        conn.execute("CREATE TEMP TABLE api_keys (revoked_at timestamptz, expires_at timestamptz) ON COMMIT DROP")
        assert send.active_api_keys(conn) == (0, 0)
        conn.execute("INSERT INTO api_keys VALUES (NULL,NULL),(now(),NULL),(NULL,now())")
        assert send.active_api_keys(conn) == (1, 1)
        conn.execute("ALTER TABLE api_keys ADD COLUMN permissions text[]")
        assert send.active_api_keys(conn) == (1, 1)
        conn.execute("UPDATE api_keys SET permissions='{}'")
        assert send.active_api_keys(conn) == (1, 0)


def test_webhook_only_migration_requires_registered_destination_and_explicit_choice():
    from test_ext_codex_jobs import _register_destination

    with _as_admin():
        kid = _create(_ADMIN_KEYS, ["search"])["id"]
        path = f"{_ADMIN_KEYS}/{kid}/migrate"
        with store._connect() as c:
            c.execute("UPDATE api_keys SET permissions=NULL WHERE id=%s", (kid,))
        body = {"revision": 0, "permissions": [], "webhook_only": True}
        assert client.post(path, json=body).status_code == 409
        _register_destination(kid)
        before = store.get_api_key_webhook(kid)
        assert client.post(path, json=dict(body, webhook_only=False)).status_code == 422
        assert client.post(path, json=dict(body, permissions=["doc"])).status_code == 422
        assert client.post(path, json=body).status_code == 200
        after = store.get_api_key_webhook(kid)
        assert after["permissions"] == []
        assert all(after[k] == before[k] for k in ("webhook_url", "webhook_secret"))
