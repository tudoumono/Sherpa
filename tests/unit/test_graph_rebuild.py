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
