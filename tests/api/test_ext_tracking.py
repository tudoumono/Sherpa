"""公開台帳を利用したフォルダ選択・変更照合。"""
import hashlib
import json
from uuid import uuid4

import pytest
from test_ext_api import _audit_writer_running, _db, _h, _key, client  # noqa: F401

from sherpa import path_rules, store
from sherpa.publication import manifest, state


@pytest.fixture
def source(tmp_path):
    root = tmp_path.resolve()
    world = "bots" + uuid4().hex[:10]
    for path in ["project/1/a.txt", "project/1/b.txt", "project/2/c.txt", "private/.env", "other/d.txt"]:
        f = root / path
        f.parent.mkdir(exist_ok=True, parents=True)
        f.write_text("example")
    store.upsert_world(world, str(root))
    try:
        sig, files, _ = manifest.scan(world)
        store.set_world_sig(world, sig, {p: item[:3] for p, item in files.items()})
        state.ensure(world)
        headers = _h(_key("track", permissions=["doc"], allowed_worlds=[world])["key"])
        yield world, root, headers
    finally:
        state.clear(world)
        store.delete_world_row(world)


def _publish(world):
    sig, files, access = manifest.scan(world)
    with state.locked(world) as (c, data):
        live = data["live"]
        live.update(id=str(uuid4()), access=access, sig=sig)
        state.save(c, data, "system", "sync", target=live, items=files)


def _post(headers, world, path="changes", scope="project/1", **params):
    return client.post("/ext/v1/" + path, headers=headers, json={
        "world": world, "scope_paths": [scope] if scope else [], **params})


def test_folders_and_replay(source):
    world, root, headers = source
    (root / "future").mkdir()
    (root / "future/new.txt").write_text("not published")
    (root / "future/bad.pdf").write_text("not pdf")
    assert client.get("/ext/v1/doc", params={"world": world, "path": "future/bad.pdf"}, headers=headers).status_code == 404
    params = {"world": world, "limit": 1}
    first = client.get("/ext/v1/folders", params=params, headers=headers).json()
    assert first["folders"] == [{"name": "other", "path": "other", "has_children": False}]
    params["cursor"] = first["next_cursor"]
    second = client.get("/ext/v1/folders", params=params, headers=headers).json()
    assert second == {"folders": [{"name": "project", "path": "project", "has_children": True}], "next_cursor": None}
    assert client.get("/ext/v1/folders", params=params, headers=headers).json() == second
    params["parent"] = "project"
    assert client.get("/ext/v1/folders", params=params, headers=headers).status_code == 409
    assert _post(headers, world, scope="").status_code == 422
    assert _post(headers, world, scope="../private").status_code == 422
    assert _post(headers, world, scope="future").json()["documents"] == []
    assert client.get("/ext/v1/doc", params={"world": world, "path": "future/new.txt"}, headers=headers).status_code == 404


def test_cursor_binding_and_expiry(source, monkeypatch):
    world, root, headers = source
    first = _post(headers, world, limit=1).json()
    cursor = first["next_cursor"]
    assert first["mode"] == "snapshot" and cursor
    second = _post(headers, world, limit=1, cursor=cursor).json()
    assert second["next_cursor"] is None and second["documents"][0]["doc_id"] == "project/1/b.txt"
    assert _post(headers, world, limit=1, cursor=cursor).json() == second
    other = _h(_key("second", permissions=["doc"])["key"])
    assert _post(other, world, limit=1, cursor=cursor).status_code == 409
    assert _post(headers, world, limit=1, scope="project", cursor=cursor).status_code == 409
    assert _post(headers, world, limit=1, cursor=cursor+"0").status_code == 409
    (root / "project/1/a.txt").unlink()
    (root / "project/1/aa.txt").write_text("new")
    _publish(world)
    assert _post(headers, world, limit=1, cursor=cursor).json()["detail"]["code"] == "resync_required"
    fresh = _post(headers, world, limit=1).json()
    assert fresh["documents"][0]["doc_id"] == "project/1/aa.txt"
    from types import SimpleNamespace
    monkeypatch.setattr("sherpa.ext.inventory.time", SimpleNamespace(time=lambda: 10**12))
    assert _post(headers, world, limit=1, cursor=fresh["next_cursor"]).status_code == 409


def test_status_and_version(source, monkeypatch):
    world, root, headers = source
    doc = _post(headers, world).json()["documents"][0]
    path = doc["doc_id"]
    params = {"world": world, "path": path}
    response = client.get("/ext/v1/doc", headers=headers, params=params)
    assert response.headers["X-Document-Version"] == doc["version"] == hashlib.sha256(response.content).hexdigest()
    def statuses():
        docs = [doc, {**doc, "doc_id": "other/d.txt"}, {**doc, "doc_id": "project/1/.env"}]
        result = _post(headers, world, "doc/status", documents=docs).json()["documents"]
        assert all(set(item) == {"doc_id", "status"} for item in result)
        assert [item["status"] for item in result[1:]] == ["unavailable", "unavailable"]
        return result[0]["status"]
    assert statuses() == "unchanged"
    (root / path).write_text("changed")
    assert statuses() == "unavailable"
    assert client.get("/ext/v1/doc", headers=headers, params=params).status_code == 404
    _publish(world)
    assert statuses() == "changed"
    with monkeypatch.context() as m:
        m.setenv(path_rules.ENV_KEY, json.dumps({world: [{"path": path, "kind": "exclude"}]}))
        assert statuses() == "unavailable"
    (root / path).unlink()
    assert statuses() == "unavailable"


def test_access_and_outage(source, monkeypatch):
    world, _, headers = source
    denied = _h(_key("noread", permissions=["search"])["key"])
    assert _post(denied, world).status_code == 403
    assert _post(headers, world+"other").status_code == 403
    assert client.get("/ext/v1/methods", headers=headers).status_code == 403
    caps = client.get("/ext/v1/capabilities", headers=headers).json()["worlds"][0]["capabilities"]
    assert caps["changes"]["available"] and not caps["methods"]["available"]
    doc = _post(headers, world).json()["documents"][0]
    assert _post(headers, world+"other", "doc/status", documents=[doc]).json()["documents"][0]["status"] == "unavailable"
    monkeypatch.setattr(state, "files", lambda *args: None)
    assert _post(headers, world, "doc/status", documents=[doc]).status_code == 503

def test_unselectable_folder_is_not_listed(source):
    world, root, headers = source
    (root / "only/invalid ").mkdir(parents=True)
    (root / "only/invalid /inner.txt").write_text("unselectable")
    (root / "project/invalid ").mkdir()
    (root / "project/invalid /inner.txt").write_text("sample")
    _publish(world)
    res = client.get("/ext/v1/folders", params={"world": world, "parent": "project"}, headers=headers)
    assert [f["name"] for f in res.json()["folders"]] == ["1", "2"]
    roots = client.get("/ext/v1/folders", params={"world": world}, headers=headers).json()["folders"]
    assert next(f for f in roots if f["path"] == "only")["has_children"] is False
