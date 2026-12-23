"""管理画面の動作確認を、独立した接続先だけに並行して送る。"""
import threading

import pytest

from sherpa import ops_background, ops_checks, ops_schedule, ops_stop, store
from sherpa.store.settings import get_system_settings


def test_parallel_progress_and_cancel(monkeypatch):
    started = threading.Barrier(4)
    release = threading.Event()
    calls = []
    records = []

    def probe(path, ids, *args):
        calls.append((path, ids[0], get_system_settings()["ocr_enabled"]))
        started.wait(3)
        assert release.wait(3)
        return [{"id": ids[0], "status": "ng" if path == "mcp" else "ok"}]

    monkeypatch.setattr(ops_background, "_latest", {})
    monkeypatch.setattr(ops_checks, "_group", probe)
    monkeypatch.setattr(store, "get_system_settings", lambda: {"ocr_enabled": False})
    monkeypatch.setattr(store, "get_system_run_settings", lambda: {})
    monkeypatch.setattr(store, "audit", lambda uid, action, *a, detail, **kw: records.append((action, detail)))
    ids = ["api.elasticsearch", "api.neo4j", "mcp.tools_list", "mcp.tools_es", "ingest.neo4j"]
    job = ops_background.start_checks(ids, False, "admin")
    try:
        started.wait(3)
        current = ops_background._latest["system"]["current"]
        assert all(item["label"] in current for item in ops_checks.select_items(ids[:3]))
        ops_background.cancel(job["run_id"], "admin")
    finally:
        release.set()
        assert ops_checks.running.acquire(timeout=4)
        ops_checks.running.release()
    result = dict(records)["admin.ops.result"]
    assert result["state"] == "cancelled" and len(calls) == 3
    assert {r["id"] for r in result["results"]} == set(ids[:3])
    assert {r["status"] for r in result["results"]} == {"ng", "ok"}


@pytest.mark.parametrize("ids", [
    ["api.elasticsearch", "mcp.tools_es", "ingest.store_roundtrip_es"],
    ["api.neo4j", "mcp.tools_graph", "ingest.store_roundtrip_graph"],
    ["mcp.tools_read", "mcp.tools_graph", "mcp.tools_es"],
    ["ingest.elasticsearch", "ingest.neo4j", "ingest.store_roundtrip_es"],
    ["api.elasticsearch", "mcp.tools_embed", "ingest.store_roundtrip_vector"],
])
def test_shared_targets_run_one_at_a_time(ids):
    active = []
    completed = []
    ops_schedule.run(ops_checks.select_items(ids), lambda items: active.append(len(items)) or True,
                     lambda item: item["id"], lambda row, rest: completed.append(row))
    assert active == [1, 1, 1]
    assert sorted(completed) == sorted(ids)


def test_shutdown_signal_reaches_parallel_checks():
    ready = threading.Barrier(3)
    release = threading.Event()
    seen = []

    def probe(item):
        ready.wait(3)
        release.wait(3)
        return ops_stop.stopping()

    ops_stop.start("test-parallel", ops_schedule.run, ops_checks.select_items(["api.elasticsearch", "api.neo4j"]),
                   bool, probe, lambda row, rest: seen.append(row))
    try:
        ready.wait(3)
        ops_stop.shutdown(timeout=0)
    finally:
        release.set()
        ops_stop.shutdown()
    assert seen == [True, True]


def test_permission_error_preserves_started_checks_and_stops_new_work():
    started = threading.Barrier(2)
    completed = []

    def probe(item):
        if item["id"] == "ingest.neo4j":
            pytest.fail("権限エラーの後に新しい確認を開始した")
        started.wait(3)
        if item["id"] == "api.neo4j":
            raise PermissionError()
        return item["id"]

    ids = ["api.elasticsearch", "api.neo4j", "ingest.neo4j"]
    with pytest.raises(PermissionError):
        ops_schedule.run(ops_checks.select_items(ids), bool, probe, lambda row, rest: completed.append(row))
    assert completed == ["api.elasticsearch"]
