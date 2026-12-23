"""復元した原本は全件を読み直し、既存の索引に対する公開記録だけを変更する。"""
import os

import pytest
from test_ext_api import _as_admin, _db, client
from test_publication_management import registered

from sherpa import embed_config, embeddings, store
from sherpa.es import base
from sherpa.publication import binding, sources, state


def _request(world, token=None, expected=202):
    url = f"/worlds/{world}/source-recheck"
    with _as_admin():
        if not token:
            token = client.get(url).json()["token"]
        response = client.post(url, json={"token": token})
        assert response.status_code == expected, response.text
        if expected == 202:
            accepted = response.json()
            assert accepted["status"] == "queued" and not accepted["verified"]
            assert accepted["files"] is None and accepted["stages"] == []
        return client.get(url).json()


def _guard(monkeypatch, sig):
    calls = []

    def read(method, path, *args, **kwargs):
        calls.append((method, path))
        if method == "GET" and path.endswith("/_mapping"):
            return {"sample": {"mappings": {"_meta": {"content_sig": sig, "doc_count": 1}}}}
        if method == "GET" and path.endswith("/_count"):
            return {"count": 1}
        if method == "GET" and path == "/":
            return {"version": {"number": "8"}}
        if method == "POST" and path.endswith("/_search"):
            return {"hits": {"total": {"value": 0}}, "_shards": {"failed": 0}, "timed_out": False}
        pytest.fail("Unexpected ES operation")

    def denied(*args, **kwargs):
        pytest.fail("Embedding during source recheck")

    monkeypatch.setattr(base, "_req", read)
    monkeypatch.setattr(embed_config, "cfg", denied)
    monkeypatch.setattr(embeddings, "embed", denied)
    monkeypatch.setattr(embeddings, "cfg", denied)
    return calls


@pytest.mark.parametrize("change", ["edit", "rename", "replace_with_copy", "missing_hash", "wrong_index", "settings"])
def test_refuse_unverified_originals(registered, monkeypatch, change):  # noqa: F811
    world, root, writes, _ = registered
    data = state.ensure(world)
    live = data["live"]
    calls = _guard(monkeypatch, "different" if change == "wrong_index" else live["sig"])
    path = root / "one.txt"
    if change == "edit":
        before = path.stat()
        path.write_text("two")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    elif change == "rename":
        path.rename(root / "new.txt")
    elif change == "replace_with_copy":
        (root / "other").mkdir()
        (root / "other" / "one.txt").write_bytes(path.read_bytes())
        path.write_text("two")
    elif change == "settings":
        from sherpa.ingest import source_scan
        monkeypatch.setattr(source_scan.graph, "MENTION_SCHEMA_VERSION", "changed")
    elif change == "missing_hash":
        with store._connect() as c:
            state._save_files(c, world, live, {"one.txt": state.files(world, live)["one.txt"][:3]})
    result = _request(world)
    assert result["status"] == "failed" and not result["verified"]
    if change == "settings":
        assert "解析機能" in result["message"]
    assert state.read(world) == data and not writes
    assert bool(calls) == (change == "wrong_index")


def test_recheck_keeps_index_and_marks_mcp_incomplete(registered, monkeypatch):  # noqa: F811
    world, root, writes, _ = registered
    data = state.ensure(world)
    live = data["live"]
    calls = _guard(monkeypatch, live["sig"])
    path = root / "one.txt"
    os.utime(path, (10, 10))
    with binding.bind(world, live):
        assert sources.excluded(world) == frozenset()
    result = _request(world)
    assert result["verified"] and result["status"] == "incomplete" and result["files"] == 1
    updated = state.read(world)["live"]
    assert updated["sig"] == live["sig"] == store.get_world(world)["last_sig"]
    assert updated["id"] != live["id"] and calls and not writes
    with binding.bind(world, updated):
        assert sources.available(world)
    path.write_text("modified")
    with binding.bind(world, updated):
        assert not sources.available(world)
    assert _request(world)["status"] == "failed"
    assert state.read(world)["live"] == updated


def test_refuse_changed_publication_token(registered, monkeypatch):  # noqa: F811
    world, _, writes, _ = registered
    before = state.ensure(world)
    calls = _guard(monkeypatch, before["live"]["sig"])
    _request(world, token="old", expected=409)
    assert state.read(world) == before and not writes and not calls


def test_only_offer_recheck_for_identical_contents(registered, monkeypatch):  # noqa: F811
    world, root, writes, _ = registered
    live = state.ensure(world)["live"]
    calls = _guard(monkeypatch, live["sig"])

    def offered():
        with _as_admin():
            response = client.get("/admin/publication/" + world)
        assert response.status_code == 200
        return response.json()["live"]["source_recheck_needed"]

    assert not offered()
    path = root / "one.txt"
    os.utime(path, (10, 10))
    assert offered()
    assert _request(world)["verified"]
    assert not offered()
    path.write_text("two")
    assert not offered()
    assert calls and not writes


def test_recheck_keeps_only_published_paths_with_copies(registered, monkeypatch):  # noqa: F811
    world, root, writes, _ = registered
    live = state.ensure(world)["live"]
    calls = _guard(monkeypatch, live["sig"])
    path = root / "one.txt"
    (root / "other").mkdir()
    copy = root / "other" / "one.txt"
    copy.write_bytes(path.read_bytes())
    (root / "added.txt").write_text("new")

    def snapshot():
        with _as_admin():
            return client.get("/admin/publication/" + world).json()

    assert not snapshot()["live"]["source_recheck_needed"]
    os.utime(path, (10, 10))
    assert snapshot()["live"]["source_recheck_needed"]
    result = _request(world)
    assert result["verified"] and result["files"] == 1
    assert "追加" in result["stages"][0]["detail"]
    updated = state.read(world)["live"]
    assert updated["sig"] == live["sig"]
    assert set(state.files(world, updated)) == {"one.txt"}
    view = snapshot()
    assert not view["live"]["source_recheck_needed"]
    assert view["live_changes"]["added"] == ["added.txt", "other/one.txt"]
    with binding.bind(world, updated):
        assert sources.available(world)
    copy.write_text("changed")
    with binding.bind(world, updated):
        assert sources.available(world)
    assert _request(world)["files"] == 1
    assert calls and not writes


@pytest.mark.parametrize("missing", ["sig", "last_sig"])
def test_recheck_never_fills_missing_signature(registered, monkeypatch, missing):  # noqa: F811
    world, root, writes, _ = registered
    data = state.ensure(world)
    live = data["live"]
    calls = _guard(monkeypatch, live["sig"])
    if missing == "sig":
        live.pop("sig")
        with store._connect() as c:
            state.save(c, data, "admin", "test")
    else:
        with store.world_lock(world):
            store.set_world_sig(world, "")
    (root / "added.txt").write_text("one")
    before = state.read(world)
    result = _request(world)
    assert not result["verified"] and result["status"] == "failed"
    assert state.read(world) == before and not writes and not calls
