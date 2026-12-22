"""ES 索引の区切りでの停止と、ベクトルの足し直しの取り込み側の扱い（`ingest/runs/`）。"""
from __future__ import annotations

import pytest

from sherpa.ingest import background, es_reflect; from sherpa.ingest.runs import change_sync, es_step; from sherpa import store; from sherpa.es import build, missing_vectors
from tests._replace_row import offline_row


def test_holdback_passes_stop_request_through_without_recording_a_failure(monkeypatch):
    """停止要求は失敗ではない。失敗の記録（ingest_runs）を作らず、呼び出し元の中断の扱いへ通す。"""
    from sherpa import worlds
    monkeypatch.setattr(worlds, "world_dir", lambda w: None)

    def stop(*a, **k):
        raise background.StopRequested()

    monkeypatch.setattr(build, "index_world", stop)
    recorded = []
    monkeypatch.setattr(es_reflect, "_record_es_index_failure", lambda *a, **k: recorded.append(a))
    with pytest.raises(background.StopRequested):
        es_step.index_world_with_human_md_holdback("w", content_sig="s", row=offline_row("w"))
    assert recorded == []


def test_holdback_still_records_other_exceptions_as_failure(monkeypatch):
    from sherpa import worlds
    monkeypatch.setattr(worlds, "world_dir", lambda w: None)

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(build, "index_world", boom)
    recorded = []
    monkeypatch.setattr(es_reflect, "_record_es_index_failure", lambda *a, **k: recorded.append(a))
    assert es_step.index_world_with_human_md_holdback("w", content_sig="s", row=offline_row("w"))["error"] == "RuntimeError"
    assert recorded


def test_sync_records_a_stop_in_the_unchanged_branch_as_interrupted(monkeypatch):
    """変更なしの分岐の ES の区切りで止まった同期は、失敗ではなく「中断」として記録して返す（起動時の自動再開の対象）。"""
    def stop(*a, **k):
        raise background.StopRequested()

    monkeypatch.setattr(change_sync, "_sync_impl", stop)
    finished = []
    monkeypatch.setattr(store, "finish_ingest_run", lambda run_id, **kw: finished.append((run_id, kw)))
    res = change_sync.sync("w", run_id=7, op="sync")
    assert res["interrupted"] is True and res["status"] == "failed" and res["changed"] is False
    assert finished[0][0] == 7 and finished[0][1]["extraction_snapshot"]["interrupted"] is True


def test_with_fill_overlays_the_remaining_and_filled_counts():
    base = {"available": True, "chunks": 10, "vectors_missing": 5}
    out = es_step._with_fill(base, {"filled": 5, "missing": 0}, "w")
    assert "vectors_missing" not in out and out["vectors_filled"] == 5      # 全部足せたので残りの印は消える
    out = es_step._with_fill(base, {"filled": 2, "missing": 3}, "w")
    assert out["vectors_missing"] == 3 and out["vectors_filled"] == 2
    assert "vectors_missing" not in es_step._with_fill(base, {"filled": 0, "missing": 0}, "w")
    result = es_step._with_fill({**base, "embed_degraded": True},
                                {"filled": 2, "missing": None, "error": "count_failed"}, "w")
    assert result == {"available": True, "chunks": 10, "vectors_filled": 2, "error": "fill_count_failed"}
    assert es_step._with_fill(None, None, "w") is None


def test_fill_disconnection_is_reported(monkeypatch):
    monkeypatch.setattr(missing_vectors.base, "available", lambda: False)
    fill = es_step._fill_missing_vectors_step("w", 0)
    assert fill["error"] == "unavailable"
    out = es_step._with_fill({"available": True, "vectors_missing": 2}, fill, "w")
    assert out == {"available": False, "error": "fill_unavailable"}


def test_fill_step_is_best_effort_but_lets_a_stop_through(monkeypatch):
    def boom(world, **kw):
        raise RuntimeError("es down")

    monkeypatch.setattr(missing_vectors, "fill_missing_vectors", boom)
    assert es_step._fill_missing_vectors_step("w", 0)["error"] == "fill_failed"

    def stop(world, **kw):
        raise background.StopRequested()

    monkeypatch.setattr(missing_vectors, "fill_missing_vectors", stop)
    with pytest.raises(background.StopRequested):
        es_step._fill_missing_vectors_step("w", 0)


def test_sync_records_low_disk_stop_so_that_resume_skips_it(monkeypatch):
    """空きの不足で止まった同期は、中断の印に止めた理由と空きを残す（起動時の自動再開はこれを見て再開しない）。"""
    def stop(*a, **k):
        raise background.LowDiskStop(8 * 1024 ** 3)

    monkeypatch.setattr(change_sync, "_sync_impl", stop)
    finished = []
    monkeypatch.setattr(store, "finish_ingest_run", lambda run_id, **kw: finished.append((run_id, kw)))
    assert change_sync.sync("w", run_id=7, op="sync")["interrupted"] is True
    snap = finished[0][1]["extraction_snapshot"]
    assert snap["interrupted"] is True and snap["stop_reason"] == "low_disk"
    assert snap["flags"] == [{"doc": None, "action": "warn", "reason": "low_disk_stop:8.0"}]


def test_fill_failure_preserves_completed_index_step(monkeypatch):
    from types import SimpleNamespace

    from sherpa import worlds
    from sherpa.ingest.runs import full_run

    monkeypatch.setattr(worlds, "world_dir", lambda w: None)
    monkeypatch.setattr(missing_vectors, "fill_missing_vectors", lambda *a, **kw: {
        "available": True, "filled": 1, "missing": None, "error": "count_failed"})
    rs = SimpleNamespace(world="w", replace_row=offline_row("w"), drep={}, stage_state={},
                         esr={"available": True, "chunks": 10, "vectors_missing": 2})
    full_run._stage_es_after(rs)
    assert rs.esr["error"] == "fill_count_failed"
    assert "vectors_missing" not in rs.stage_state["es_summary"]
    assert "failed:es" not in rs.replace_row._offline
    rs.esr = {"available": True, "error": "bulk_failed"}
    full_run._stage_es_after(rs)
    assert "failed:es" in rs.replace_row._offline
