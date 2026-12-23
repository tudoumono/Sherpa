"""公開先ごとの進捗と原本の一致を確認する。"""
import uuid

import pytest
from fastapi import BackgroundTasks

from sherpa.ingest import graph_rebuild as rebuild
from sherpa.ingest import source_scan

pytestmark = pytest.mark.unit


def test_result_belongs_to_requested_publication(monkeypatch):
    world = uuid.uuid4().hex
    live = {"id": "one"}
    monkeypatch.setattr(rebuild.state, "read", lambda w: {"live": live})
    monkeypatch.setattr(rebuild.store, "audit", lambda *args: None)
    tasks = BackgroundTasks()
    for _ in range(2):
        assert rebuild.start(world, "operator", tasks)["status"] == "queued"
    assert len(tasks.tasks) == 1
    rebuild._publish(world, "one", {"status": "completed"})
    assert rebuild.latest(world)["status"] == "completed"
    first = rebuild.latest(world)["request_id"]
    assert first and rebuild.start(world, "operator", tasks)["request_id"] != first
    live["id"] = "two"
    assert rebuild.latest(world)["status"] == "idle"


def test_old_analyzer_is_allowed_but_changed_sources_are_blocked(tmp_path, monkeypatch):
    world = "sample"
    source = tmp_path / "sample.cbl"
    source.write_text("first")
    monkeypatch.setattr(source_scan.worlds, "world_dir", lambda w: tmp_path)
    with rebuild.resolve_settings.pinned(world, settings={}):
        _, files = source_scan.world_state(world)
        monkeypatch.setattr(rebuild.store, "get_world", lambda w: {"last_manifest": files, "last_sig": "old"})
        assert rebuild._snapshot(world, None)
        source.write_text("changed")
        with pytest.raises(rebuild.Blocked):
            rebuild._snapshot(world, None)


def test_legacy_source_without_manifest_requires_current_publication(tmp_path, monkeypatch):
    world = "sample"
    (tmp_path / "sample.cbl").write_text("first")
    monkeypatch.setattr(source_scan.worlds, "world_dir", lambda w: tmp_path)
    monkeypatch.setattr(rebuild.store, "get_world", lambda w: {"last_sig": ""})
    monkeypatch.setattr(rebuild.state, "files", lambda w, live: None)
    monkeypatch.setattr(rebuild.manifest, "reading_conditions", lambda w, root: "access")
    with rebuild.resolve_settings.pinned(world, settings={}):
        live = {"id": "sample"}
        with pytest.raises(rebuild.Blocked):
            rebuild._snapshot(world, live)
        stamp = {}
        sig = rebuild._snapshot(world, live, stamp)
        assert stamp == dict(sig=sig, id="sample", access="access")
        monkeypatch.setattr(rebuild.store, "get_world", lambda w: {"last_sig": sig})
        retry = {}
        rebuild._snapshot(world, live, retry)
        assert stamp == retry
        monkeypatch.setattr(rebuild.store, "get_world", lambda w: {"last_sig": ""})
        with pytest.raises(rebuild.Blocked):
            rebuild._snapshot(world, dict(live, access="prior"), {})


def test_graph_progress_is_local_to_job():
    from sherpa.publication import progress
    from sherpa.ingest import substage

    with progress.track("sample", "graph"), substage.observe(progress.report):
        with substage.step("graph_defs", "ソースを解析中", 500) as step:
            step.tick(200)
            assert "200 / 500" in progress.message("sample", "graph")
            assert not progress.message("other", "graph")
    assert not progress.message("sample", "graph")


def test_direct_graph_does_not_unlock_search_or_survive_source_change(tmp_path, monkeypatch):
    from sherpa.publication import binding, graph_sources, sources

    world = "sample"
    source = tmp_path / "sample.cbl"
    source.write_text("first")
    monkeypatch.setattr(source_scan.worlds, "world_dir", lambda w: tmp_path)
    monkeypatch.setattr(graph_sources, "generation", lambda w, connect: "generation")
    monkeypatch.setattr(rebuild.manifest, "reading_conditions", lambda w, root: "access")
    with rebuild.resolve_settings.pinned(world, settings={}):
        stamp = dict(id="one", sig=source_scan.world_signature(world), access="access", generation="generation")
        live = dict(id="one", status="ready", slot="B", graph_source=stamp)
        with binding.select(world, live), sources.checking(world):
            assert sources.graph_excluded(world) == frozenset()
            assert sources.excluded(world) is None
            assert not sources.available(world)
        with binding.select(world, live), sources.checking(world):
            stamp["generation"] = "other"
            assert sources.graph_excluded(world) is None
        stamp["generation"] = "generation"
        source.write_text("changed")
        with binding.select(world, live), sources.checking(world):
            assert sources.graph_excluded(world) is None


@pytest.mark.parametrize("change", ["add", "edit", "remove"])
def test_explicit_graph_refresh_uses_only_current_originals(tmp_path, monkeypatch, change):
    world = "sample"
    (tmp_path / "keep.cbl").write_text("keep")
    source = tmp_path / "sample.cbl"
    source.write_text("first")
    monkeypatch.setattr(source_scan.worlds, "world_dir", lambda w: tmp_path)
    monkeypatch.setattr(rebuild.store, "get_world", lambda w: {"last_sig": "previous"})
    monkeypatch.setattr(rebuild.manifest, "reading_conditions", lambda w, root: "access")
    with rebuild.resolve_settings.pinned(world, settings={}):
        live = dict(id="one", status="ready", sig=source_scan.world_signature(world), access="access")
        stamp = {}
        assert rebuild._snapshot(world, live, stamp) == live["sig"]
        assert stamp == {}
        if change == "add":
            (tmp_path / "added.cbl").write_text("added")
        elif change == "edit":
            source.write_text("changed")
        else:
            source.unlink()
        sig = rebuild._snapshot(world, live, stamp)
        assert sig != live["sig"]
        assert stamp == dict(id="one", sig=sig, access="access")
        with rebuild.binding.select(world, live):
            with rebuild.sources.originals_only(world):
                assert not rebuild.sources.available(world)
                assert rebuild.sources.derived_roots(world) is None
            assert rebuild.sources.available(world)


def test_pending_graph_never_uses_publication_as_fallback():
    world = "sample"
    live = dict(id="one", status="ready", graph_pending=True)
    with rebuild.binding.select(world, live), rebuild.sources.checking(world):
        assert rebuild.sources.graph_excluded(world) is None
