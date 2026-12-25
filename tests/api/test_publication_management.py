"""公開操作・確認後の変更・中断復旧。検索ストアへの接続だけを代替する。"""
from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi import HTTPException
from test_ext_api import _as_admin, _db, _login, _logout, _mk_user, _sfx, client

from sherpa import store
from sherpa.publication import manifest, runtime, state


@pytest.fixture
def registered(_db, tmp_path, monkeypatch):  # noqa: F811
    world = "pub" + uuid4().hex[:10]
    root = tmp_path.resolve()
    (root / "one.txt").write_text("one")
    store.upsert_world(world, str(root))
    sig, items, _ = manifest.scan(world)
    store.set_world_sig(world, sig, {name: item[:3] for name, item in items.items()})
    current = {"provider": "azure", "model": "example", "dimensions": 512}
    future = {"provider": "ollama", "model": "local", "dimensions": 1024}
    writes = []
    monkeypatch.setattr(runtime, "preflight", lambda *args: None)
    monkeypatch.setattr(runtime, "verify_target", lambda *args: None)
    monkeypatch.setattr(runtime, "settings", lambda w: dict(future))
    monkeypatch.setattr(runtime, "existing", lambda w: dict(current))
    monkeypatch.setattr(runtime, "inspect_slot", lambda w, slot: {
        **slot["settings"], "documents": 1, "errors": 0, "missing": 0, "blocked": []})
    monkeypatch.setattr(runtime, "capacity", lambda w, data: {
        "free_bytes": 200, "required_bytes": 100, "shared_bytes": 0})
    monkeypatch.setattr(runtime, "build", lambda w, s, op, actor: writes.append((op, s["slot"], s["settings"])))
    monkeypatch.setattr(runtime, "delete", lambda w, s: writes.append(("delete", s["slot"])))
    try:
        yield world, root, writes, future
    finally:
        with store._connect() as c:
            c.execute("DELETE FROM public.search_publications WHERE world=%s", (world,))
        store.delete_world_row(world)


def _post(world, action, status=200, token=None, **fields):
    path = "/admin/publication/" + world
    if not token:
        token = client.get(path).json()["token"]
    response = client.post(path, json={"token": token, "action": action, **fields})
    assert response.status_code == status, response.text
    return response.json()


def test_dimension_measured_during_build_is_not_a_setting_change(registered, monkeypatch):
    world, _root, _writes, future = registered
    future.update(provider="infinity", dimensions=None)
    monkeypatch.setattr(runtime, "preflight", lambda w, slot, *args: slot["settings"].update(dimensions=4))
    with _as_admin():
        assert _post(world, "build")["standby"]["dimensions"] == 4
        assert _post(world, "switch")["live"]["slot"] == "B"
        assert _post(world, "switch")["live"]["slot"] == "A"


def test_standby_preserves_settings_and_refuses_stale_confirmation(registered):
    world, root, writes, future = registered
    with _as_admin():
        built = _post(world, "build")
        assert built["live"]["slot"] == "A" and built["standby"]["slot"] == "B"
        _post(world, "build", 409)
        assert len(writes) == 1
        future["dimensions"] = 2048
        _post(world, "switch", 409, built["token"])
        (root / "one.txt").write_text("two")
        _post(world, "switch", 409)
        updated = _post(world, "update", approved=True)
        assert writes[-1][1:] == ("A", {"provider": "azure", "model": "example", "dimensions": 512})
        assert updated["changes"]["modified"] == ["one.txt"]
        assert updated["standby"]["id"] == built["standby"]["id"]
        refreshed = _post(world, "refresh")
        assert writes[-1][1] == "B" and writes[-1][2]["dimensions"] == 1024
        assert refreshed["live"]["slot"] == "A"
        assert _post(world, "switch")["live"]["slot"] == "B"
        assert _post(world, "switch")["live"]["slot"] == "A"
        _post(world, "delete", 409, slot="A")
        assert _post(world, "delete", slot="B")["standby"] is None
        assert writes[-1] == ("delete", "B")


def test_publication_requires_admin_and_explicit_manual_update(registered):
    world, root, writes, _ = registered
    _login(*_mk_user(_sfx()))
    try:
        assert client.get("/admin/publication/" + world).status_code == 403
        _post(world, "build", 403, "invalid")
    finally:
        _logout()
    with _as_admin():
        _post(world, "mode", mode="manual")
        _post(world, "update", 409)
        assert not writes
        _post(world, "mode", mode="auto")
        assert _post(world, "build")["live"]["slot"] == "B"
        (root / "one.txt").unlink()
        (root / "other.txt").write_text("one")
        _post(world, "switch", 409)
        assert state.read(world)["live"]["slot"] == "B"


def test_interruption_holds_live_and_quarantines_candidate(registered):
    world, _, _, _ = registered
    with _as_admin():
        _post(world, "build")
        with state.locked(world) as (c, data):
            data.update(busy=True, target="standby")
            state.save(c, data, "system", "build_started")
            with pytest.raises(HTTPException) as exc, state.locked(world):
                pytest.fail("同時に操作できてしまった")
            assert exc.value.status_code == 409
        _post(world, "switch", 409)
        recovered = state.read(world)
        assert not recovered["busy"]
        assert recovered["live"]["slot"] == "A"
        assert recovered["standby"]["status"] == "failed"


def test_capacity_shortfall_prevents_build(registered, monkeypatch):
    world, _, writes, _ = registered
    monkeypatch.setattr(runtime, "capacity", lambda w, data: {"free_bytes": 1, "required_bytes": 2})
    with _as_admin():
        _post(world, "build", 507)
    assert not writes


def test_change_during_model_check_prevents_switch(registered, monkeypatch):
    world, root, _, _ = registered
    with _as_admin():
        _post(world, "build")
        monkeypatch.setattr(runtime, "verify_target", lambda *a: (root / "one.txt").write_text("two"))
        _post(world, "switch", 409)
        assert state.read(world)["live"]["slot"] == "A"


def test_published_with_flags_records_new_manifest(registered):
    from sherpa.publication import updates

    world, root, _, _ = registered
    state.ensure(world)
    (root / "one.txt").write_text("new")
    sig, files, _ = manifest.scan(world)

    def sync():
        store.set_world_sig(world, sig, {name: item[:3] for name, item in files.items()})
        return {"status": "auto_published_with_flags"}

    updates.run(world, "sync", sync)
    assert state.read(world)["live"]["sig"] == sig


def test_only_additions_keep_published_search_available(registered):
    from sherpa.publication import answers, sources

    world, root, _, _ = registered
    state.ensure(world)
    (root / "extra.txt").write_text("new")
    with answers.execution(world):
        assert sources.available(world)
    (root / "one.txt").unlink()
    with answers.execution(world):
        assert not sources.available(world)


def test_unreachable_replacement_keeps_previous_standby(registered, monkeypatch):
    world, _, writes, future = registered

    def unavailable(*args):
        raise HTTPException(409, "接続不可")

    with _as_admin():
        _post(world, "build")
        before = state.read(world)
        future["model"] = "unreachable"
        monkeypatch.setattr(runtime, "preflight", unavailable)
        _post(world, "build", 409, overwrite=True)
        assert state.read(world) == before
        assert len(writes) == 1
        assert _post(world, "switch")["live"]["model"] == "local"


def test_first_index_checks_separate_es_volume(monkeypatch):
    from sherpa import es_publish
    from sherpa.es import indices
    from sherpa.publication import binding

    live = state.new_slot("A", {"dimensions": 512})
    standby = state.new_slot("B", {"dimensions": 1024})
    monkeypatch.setattr(indices, "store_bytes", lambda w: 0 if binding.secondary(w) else 1 << 30)
    monkeypatch.setattr(indices, "_es_free_bytes", lambda: es_publish.space_need(2 << 30) - 1)
    with pytest.raises(HTTPException) as error:
        runtime.check_index_space("sample", live, standby)
    assert error.value.status_code == 507


@pytest.mark.parametrize("via", ["answer", "http"])
def test_first_read_of_legacy_data_checks_sources_before_admin_visit(registered, via):
    from contextlib import ExitStack
    from sherpa.publication import answers, binding, middleware, sources

    world, root, _, _ = registered
    assert state.read(world) is None
    (root / "one.txt").write_text("replacement")
    with ExitStack() as stack:
        if via == "answer":
            stack.enter_context(answers.execution(world))
        else:
            selected, slot = middleware._acquire(stack)
            assert selected == world
            stack.enter_context(binding.select(world, slot))
            stack.enter_context(sources.checking(world))
        assert binding.current(world)["slot"] == "A"
        assert not sources.available(world)
        with pytest.raises(HTTPException):
            with binding.exclusive(world, "A"):
                pytest.fail("読み取り中の切り替え")


def test_graph_rebuild_distinguishes_publication_and_reader_locks(registered, monkeypatch):
    from sherpa.ingest import graph_rebuild
    from sherpa.publication import binding

    world = registered[0]
    live = state.ensure(world)["live"]
    monkeypatch.setattr(graph_rebuild, "_READ_WAIT_SECONDS", 0)
    with _as_admin():
        url = f"/worlds/{world}/graph-rebuild"
        for lock, reason in [(state.locked(world), "公開操作が進行中"),
                             (binding.bind(world, live), "検索データが使用中")]:
            with lock:
                assert client.post(url).status_code == 202
                result = client.get(url).json()
                assert result["status"] == "failed"
                assert reason in result["message"]


@pytest.mark.parametrize("issue", [None, "era_mismatch", "count_mismatch", "no_stamp", "build_marks_changed"])
def test_only_graph_format_mismatch_offers_rebuild(registered, monkeypatch, issue):
    world, _, _, _ = registered
    live = state.ensure(world)["live"]
    monkeypatch.setattr(runtime.indices, "_index_meta_read", lambda w: (None, True))
    monkeypatch.setattr(runtime.world_neo4j_meta, "check_graph_counts", lambda *a: issue)
    _, mismatch = runtime._integrity(world, live, store.get_world(world))
    assert mismatch is (issue == "era_mismatch")


def test_unregister_waits_for_reader_then_runs_only_once(registered):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from sherpa.publication import binding, updates

    world = registered[0]
    live = state.ensure(world)["live"]
    calls = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        with binding.bind(world, live):
            task = pool.submit(updates.run, world, "delete", lambda: calls.append(world) or True)
            with pytest.raises(TimeoutError):
                task.result(timeout=0.25)
            assert not calls
        assert task.result(timeout=3)
    assert calls == [world] and state.read(world) is None


def test_unregister_busy_preserves_registration_and_reports_cause(registered, monkeypatch):
    from sherpa.ingest import jobs
    from sherpa.publication import binding, updates

    world, root = registered[:2]
    live = state.ensure(world)["live"]
    monkeypatch.setattr(updates, "_DELETE_WAIT_MS", 80)
    with _as_admin() as uid, binding.bind(world, live):
        run = store.start_ingest_run(world)
        jobs.run_job("delete", world, {"uid": uid}, run["id"])
        response = client.get(f"/worlds/{world}/status")
        assert response.status_code == 200
        result = response.json()
        assert result["last_run_status"] == "failed"
        assert "使用中" in result["last_failure_message"]
    assert store.get_world(world) and state.read(world)["live"] == live
    assert (root / "one.txt").read_text() == "one"
