"""非公開のグラフと ES の並行構築、失敗・中断時の公開制御。"""
from __future__ import annotations

from sherpa.es import build
from sherpa.es.build import build_index as real_build_index
from sherpa.ingest.runs import full_run
from tests._ingest_stubs import stub_es_index, stub_graph_load
from tests._worker_pipeline import _stub_pipeline  # noqa: F401


def test_parallel_write_keeps_es_work_unpublished_on_graph_failure(monkeypatch, _stub_pipeline):
    """書込みは同時に進む。未完成の組は公開せず、グラフが復旧した次回は公開できる。"""
    from contextvars import ContextVar
    from threading import Barrier

    pinned = ContextVar("test_publication_slot")
    pinned.set("B")
    both = Barrier(2, timeout=0.5)
    calls = []

    def write(*args, **kwargs):
        calls.append(("neo4j", pinned.get()))
        both.wait()
        raise ConnectionError

    def build_index(world, **kwargs):
        calls.append(("es", pinned.get()))
        both.wait()
        return None, build.Held(world, "temporary", lambda: calls.append("published"))

    stub_graph_load(monkeypatch, write)
    monkeypatch.setattr(build, "build_index", build_index)
    monkeypatch.setattr(build.Held, "discard", lambda self: calls.append("discard"))
    result = full_run.run("w")
    assert result["status"] == "failed"
    assert result["run"]["extraction_snapshot"]["es"]["built_unpublished"]
    assert sorted(calls[:2]) == [("es", "B"), ("neo4j", "B")]
    assert calls[2:] == ["discard"]
    assert not _stub_pipeline["set_world_sig_calls"]

    stub_graph_load(monkeypatch, lambda *a, **kw: (1, 1))
    stub_es_index(monkeypatch, lambda *a, **kw: {"available": True})
    assert full_run.run("w")["status"].startswith("auto_published")


def test_both_indexes_failed_reported(monkeypatch, _stub_pipeline):
    def down(*args, **kw):
        raise ConnectionError

    stub_graph_load(monkeypatch, down)
    stub_es_index(monkeypatch, down)
    result = full_run.run("w")
    assert result["status"] == "failed"
    assert {f["reason"].split(":")[0] for f in result["flags"]} == {"graph_reflect_failed", "es_index_failed"}
    assert not _stub_pipeline["set_world_sig_calls"]


def test_stop_while_waiting_for_graph_keeps_both_unpublished(monkeypatch, _stub_pipeline):
    from threading import Event
    from sherpa.ingest import background, substage

    waiting = Event()
    calls = []

    def write(*args, **kw):
        assert waiting.wait(2)
        background.request_stop()
        return (1, 1)

    def observe(label, done, total):
        if label == "Neo4j への反映を待っています":
            waiting.set()

    def build_index(world, **kw):
        return None, build.Held(world, "temporary", lambda: calls.append("published"))

    stub_graph_load(monkeypatch, write)
    monkeypatch.setattr(build, "build_index", build_index)
    monkeypatch.setattr(build.Held, "discard", lambda self: calls.append("discard"))
    background.bind_run(1)
    try:
        with substage.observe(observe):
            result = full_run.run("w")
    finally:
        background.unbind_run()
        background._stop_event.clear()

    assert result["status"] == "failed" and result["interrupted"]
    assert calls == ["discard"]
    assert not _stub_pipeline["set_world_sig_calls"]


def test_graph_failure_stops_next_es_batch_and_discards_only_draft(monkeypatch, _stub_pipeline):
    from threading import Event
    from sherpa.es import checkpoints, indices

    started = Event()
    calls = []

    def write(*args, **kw):
        assert started.wait(2)
        raise ConnectionError

    def index(world, *args, **kw):
        indices._building[world] = "temporary"
        started.set()
        checkpoints._graph_job.get().result(timeout=2)
        checkpoints._stop_point()
        calls.append("next batch")

    stub_graph_load(monkeypatch, write)
    monkeypatch.setattr(build, "build_index", real_build_index)
    monkeypatch.setattr(build, "_index_world", index)
    monkeypatch.setattr(build, "_discard_building", lambda world: calls.append(indices._building[world]))
    result = full_run.run("w")

    assert result["status"] == "failed" and not result.get("interrupted")
    assert [flag["reason"].split("@")[0] for flag in result["flags"]] == ["graph_reflect_failed:ConnectionError"]
    assert calls == ["temporary"]
    assert not _stub_pipeline["set_world_sig_calls"]
    checkpoints._stop_point()
