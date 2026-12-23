"""変更のない資料の検索索引修復と埋め込みの追加処理。"""
from __future__ import annotations

import pytest

from sherpa import store
from sherpa.es import build, base, freshness, missing_vectors
from sherpa.ingest.runs import es_step
from sherpa import webhooks
from sherpa.ingest.derived import sigs, human_refresh
from tests._ingest_stubs import sync_offline as _sync
from tests._replace_row import offline_row
from tests.unit._worker_refresh import _ocr_on, _offline_rows, _refresh_world  # noqa: F401
from tests.unit._worker_refresh import _bump_marker, _capture_finish, _flag_reasons, _index_world_returns


def test_sync_human_md_only_drift_still_reaches_es_repair_same_call(_stub, monkeypatch):
    # human_md drift で `refresh_human_md` が "handled" を返しても、同じ sync 内で ES の自己修復まで到達する
    # （rag_chunks が無効な文書は legacy `{rel}.md` へ縮退するため、ここで打ち切ると ES が古いまま残る）。
    dmd = _stub["dmd"]
    monkeypatch.setattr(sigs, "_current_human_md_sig", lambda: "bumped-human-md-version")
    assert human_refresh.human_md_sig_drift(_stub["wd"], dmd) is True
    monkeypatch.setattr(freshness, "needs_reindex", lambda world, sig, **kw: True)

    res = _sync("w")
    assert human_refresh.human_md_sig_drift(_stub["wd"], dmd) is False
    assert _stub["calls"]["index_world"] == ["sig"]
    assert res["status"] == "unchanged" and res["changed"] is False


def test_sync_unchanged_es_repair_progress_throttled_and_dedupes_same_value(_stub, monkeypatch):
    # unchanged 分岐の ES 自己修復の progress は `_run_locked` 側と同じ「100 件間隔の間引き＋同値抑止」を適用する。
    monkeypatch.setattr(freshness, "needs_reindex", lambda world, sig, **kw: True)

    def _index_world_holdback(world, *, content_sig=None, run_id=None, progress=None, **kw):
        for done in (0, 1, 1, 2, 150, 150, 300, 300):
            progress(done, 300)
        return {"available": True, "indexed": 300, "chunks": 300}
    monkeypatch.setattr(es_step, "index_world_with_human_md_holdback", _index_world_holdback)

    recorded: list[dict] = []
    monkeypatch.setattr(store, "update_ingest_run_progress", lambda run_id, payload: recorded.append(payload))
    monkeypatch.setattr(store, "finish_ingest_run", lambda *a, **k: None)
    monkeypatch.setattr(webhooks, "notify_run_terminal", lambda *a, **k: None)

    res = _sync("w", run_id=999)
    assert res["status"] == "unchanged"
    # total == 300 で絞り、直前のステージ遷移記録（total=None）を除外する
    done_values = [r["done"] for r in recorded if r["stage"] == "es_index" and r["total"] == 300]
    assert done_values == [0, 150, 300]


def test_sync_self_heal_success_confirms_human_md_markers_and_finalizes_run(_stub, monkeypatch):
    # ES 自己修復の index_world 成功で `.human_md_es_sig` と ES の `_meta.human_md_sig` を確定する
    # （meta を放置すると次回 sync が古い値を検知して再索引し続け、収束しない）。受付 run は auto_published。
    dmd = _stub["dmd"]
    finished = _capture_finish(monkeypatch)
    monkeypatch.setattr(freshness, "needs_reindex", lambda world, sig, **kw: True)
    meta_calls: list[str] = []
    monkeypatch.setattr(freshness, "confirm_human_md_meta", lambda world: meta_calls.append(world) or True)

    res = _sync("w", run_id=999)

    assert res["status"] == "unchanged"
    marker = dmd / ".human_md_es_sig"
    assert marker.is_file()
    assert marker.read_text(encoding="utf-8").strip() == sigs._current_human_md_sig()
    assert meta_calls == ["w"]
    assert len(finished) == 1 and finished[0]["run_id"] == 999
    assert finished[0]["status"] == "auto_published"
    # 実行した工程の所要時間と取得できた計数を snapshot に残す。返していない embedded はキーごと省略
    snap = finished[0]["extraction_snapshot"]
    assert "scanning" in snap["stage_timings"] and "es_index" in snap["stage_timings"]
    assert snap["stage_timings"]["scanning"]["elapsed_ms"] >= 0
    assert snap["counts"]["es_indexed"] == 1
    assert snap["counts"]["scanned"] == 0                   # `world_state` フェイクの manifest={} 由来
    assert snap["counts"]["scan_passes"] == 1
    assert "embedded_chunks" not in snap["counts"]


def test_sync_self_heal_bulk_errors_skips_marker_and_records_failure(_stub, monkeypatch):
    # 部分失敗なら `.human_md_es_sig` を確定せず（次回 sync が再試行）、失敗を ingest_runs へ記録する。
    dmd = _stub["dmd"]
    recorded: list[dict] = []
    monkeypatch.setattr(store, "add_ingest_run", lambda world, **kw: recorded.append({"world": world, **kw}))
    monkeypatch.setattr(freshness, "needs_reindex", lambda world, sig, **kw: True)
    _index_world_returns(monkeypatch, error="bulk_errors")

    res = _sync("w")
    assert res["status"] == "failed"
    marker = dmd / ".human_md_es_sig"
    assert not marker.is_file()
    assert len(recorded) == 1
    assert recorded[0]["status"] == "failed"
    assert recorded[0]["extraction_snapshot"]["error"] == "bulk_errors"

    _index_world_returns(monkeypatch)   # 次回 sync で直る
    assert _sync("w")["status"] == "unchanged"
    assert marker.is_file()
    assert len(recorded) == 1           # 成功時は失敗記録を増やさない


def test_sync_self_heal_failure_with_run_id_folds_into_same_run_not_a_new_one(_stub, monkeypatch):
    new_runs: list[dict] = []
    monkeypatch.setattr(store, "add_ingest_run", lambda world, **kw: new_runs.append({"world": world, **kw}))
    finished = _capture_finish(monkeypatch)
    monkeypatch.setattr(freshness, "needs_reindex", lambda world, sig, **kw: True)
    monkeypatch.setattr(build, "index_world",
                        lambda world, content_sig=None, **kw: {"available": True, "error": "bulk_errors"})

    res = _sync("w", run_id=999)
    assert res["status"] == "failed"
    assert new_runs == []                                  # 別 run は作られない
    assert len(finished) == 1 and finished[0]["run_id"] == 999
    assert finished[0]["status"] == "failed"
    assert any(r and r.startswith("es_repair_failed") for r in _flag_reasons(finished))


def test_index_world_holdback_drops_marker_before_reindex_prevents_stale_confirmation(_stub, monkeypatch):
    # 確定済みの `.human_md_es_sig` から別の再索引が走り bulk が部分失敗しても、再索引前にマーカーを
    # 無効化しているので確定値は残らず、bulk が直るまで pending のまま再索引され続ける。
    wd, dmd = _stub["wd"], _stub["dmd"]
    assert sigs.confirm_human_md_es_sig(wd, dmd) is True
    assert sigs.human_md_es_sig_drift(dmd) is False

    _index_world_returns(monkeypatch, error="bulk_errors")
    for _ in range(2):
        esr = es_step.index_world_with_human_md_holdback("w", content_sig="sig", row=offline_row("w"))
        assert esr.get("error") == "bulk_errors"
        assert sigs.human_md_es_sig_drift(dmd) is True

    _index_world_returns(monkeypatch)
    esr3 = es_step.index_world_with_human_md_holdback("w", content_sig="sig", row=offline_row("w"))
    assert not esr3.get("error")
    assert sigs.human_md_es_sig_drift(dmd) is False


@pytest.mark.parametrize("error", ["bulk_failed", None])
def test_refresh_never_runs_two_index_builds_in_one_sync(_stub, monkeypatch, error):
    _bump_marker(_stub["dmd"], ".rag_sig")
    calls = []

    def index(world, **kw):
        calls.append(world)
        return {"available": True, "indexed": 1, "chunks": 1, "embedded": 4, "error": error}

    monkeypatch.setattr(build, "index_world", index)
    monkeypatch.setattr(freshness, "needs_reindex", lambda *a: True)
    finished = _capture_finish(monkeypatch)
    assert _sync("w", run_id=999)["status"] == "failed"
    assert calls == ["w"]
    summary = finished[0]["extraction_snapshot"]["es"]
    assert summary["embedded"] == 4 and summary["error"] == (error or "index_not_confirmed")


@pytest.mark.parametrize("stale,remaining,expected", [(True, 0, "failed"), (None, 0, "failed"),
                                                       (False, 3, "failed"), (False, 0, "unchanged")])
def test_explicit_fill_never_rebuilds(_stub, monkeypatch, stale, remaining, expected):
    from sherpa import embedding_choice
    calls = []
    monkeypatch.setattr(base, "available", lambda: True)
    monkeypatch.setattr(freshness, "needs_reindex", lambda world, sig: stale)
    monkeypatch.setattr(missing_vectors.indices, "count", lambda w: 5)
    monkeypatch.setattr(missing_vectors, "fill_missing_vectors",
                        lambda world, **kw: calls.append(world) or {"available": True, "filled": 1, "missing": remaining})
    prior = {"rag_degraded": 1, "rag_degraded_by_reason": {"empty": 1}}
    monkeypatch.setattr(store, "get_latest_es_success", lambda world: prior)
    finished = _capture_finish(monkeypatch)
    with embedding_choice.selected("fill"):
        res = _sync("w", run_id=999)
    if expected == "unchanged":
        assert prior.items() <= finished[0]["extraction_snapshot"]["es"].items()
    assert res["status"] == expected
    assert calls == (["w"] if stale is False else [])
    assert not _stub["calls"]["run"] and not _stub["calls"]["index_world"]


def test_only_matching_interrupted_fill_resumes():
    from sherpa.ingest import replace_guard

    def fixed(**fields):
        state = {"source_state": "fixed", "source_sig": "sig", "settings": {"_fill_only": True}}
        return offline_row("w", **{**state, **fields})

    assert replace_guard.can_fill(fixed(), "sig")
    assert not replace_guard.can_fill(fixed(), "other")
    assert not replace_guard.can_fill(fixed(settings={}), "sig")
    assert not replace_guard.can_fill(fixed(settings={"_fill_only": True, "es": {}}), "sig")
    assert not replace_guard.can_fill(fixed(items={"es": "pending"}), "sig")
    assert not replace_guard.can_fill(fixed(old_things={"es": ["index"]}), "sig")
