"""変更なしの更新で ES に届かないときの回の記録（`runs.unchanged_sync`）と、ES が戻った後の回を pin する。

ES の HTTP（`es.base._req`）を「止まっている／動いている」で切り替える。回の記録・ES の記録の読み出しは試験用の DB を使い、
取り込みの画面と同じ `run_summary._run_state` で `es_state`・回の状態・注意を読む。Neo4j とワールドの解決、
動いているときの ES の張り直しの判定（`freshness.needs_reindex`・索引は最新として扱う）と、Webhook の配送待ちへの保存は差し替える。
"""
from __future__ import annotations

import contextlib
import urllib.error
import uuid

import openpyxl
import pytest

from sherpa import corpus_docs, store, text_encoding, webhooks, worlds
from sherpa.es import base, build, freshness
from sherpa.ingest import world_neo4j
from sherpa.ingest.derived import publish
from sherpa.ingest.runs import change_sync, full_run, graph_reflect
from sherpa.routers.world_admin import run_summary
from tests._replace_row import offline_row, use_offline_rows


def _build_world(tmp_path, world):
    wd = tmp_path / "world"
    wd.mkdir()
    dmd = tmp_path / "derived"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"], ws["B1"] = "No", "内容"
    ws["A2"], ws["B2"] = 1, "サンプル内容"
    wb.save(wd / "a.xlsx")
    rep = publish.build_derived(wd, dmd, row=offline_row(world))
    assert rep["evidence_ir_failed"] == 0 and rep["rag_failed"] == 0
    return wd, dmd


@pytest.fixture
def env(monkeypatch, tmp_path, request):
    use_offline_rows(monkeypatch)
    monkeypatch.setattr("sherpa.store.get_system_settings", lambda **kw: {})
    world = f"esu{uuid.uuid4().hex[:10]}"
    from sherpa.publication import state
    request.addfinalizer(lambda: state.clear(world))
    wd, dmd = _build_world(tmp_path, world)
    monkeypatch.setattr(worlds, "world_dir", lambda w: wd)
    monkeypatch.setattr(worlds, "derived_md_dir", lambda w: dmd)
    monkeypatch.setattr(full_run, "world_state", lambda w, **kw: ("sig", {}))
    settled = text_encoding.stamp_detect_version(corpus_docs.empty_scan_report())
    monkeypatch.setattr(store, "get_world", lambda w: {"last_sig": "sig", "last_manifest": {}, "last_doc_count": 0,
                                                       "last_scan_report": settled})
    monkeypatch.setattr(change_sync, "_derived_stale", lambda w: False)

    @contextlib.contextmanager
    def _noop_lock(world_id):
        yield
    monkeypatch.setattr(store, "world_lock", _noop_lock)
    monkeypatch.setattr(world_neo4j, "check_graph_counts", lambda *a, **kw: None)
    monkeypatch.setattr(graph_reflect, "_reflect_graph_after_rag_rewrite", lambda w, **kw: None)

    es = {"down": False, "down_at_next_check": False}

    def _req(method, path, body=None, **kw):
        if es["down_at_next_check"] and path == "/":
            es["down"] = True
        if es["down"]:
            raise urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))
        if path.endswith("/_mapping"):
            return {"index": {"mappings": {}}}
        return {"count": 0} if path.endswith("/_count") else {}
    monkeypatch.setattr(base, "_req", _req)
    real_needs_reindex = freshness.needs_reindex
    monkeypatch.setattr(freshness, "needs_reindex",
                        lambda w, sig, **kw: real_needs_reindex(w, sig, **kw) if es["down"] else False)

    sent = []
    monkeypatch.setattr(store, "list_webhook_keys_for_world", lambda w: [{"id": 1}])
    monkeypatch.setattr(webhooks, "_enqueue", lambda key_id, payload: sent.append(payload))
    return {"world": world, "es": es, "sent": sent, "dmd": dmd}


def _seed_es_success(world, chunks=5, **extra):
    run_id = store.start_ingest_run(world)["id"]
    store.finish_ingest_run(run_id, status="auto_published", extraction_snapshot={
        "changed": True, "es": {"available": True, "error": None, "chunks": chunks, "indexed": chunks, **extra}})


def _unchanged_update(env):
    run_id = store.start_ingest_run(env["world"])["id"]
    res = change_sync.sync(env["world"], run_id=run_id, op="refresh")
    assert res["status"] == "unchanged"
    state = run_summary._run_state(env["world"])
    return state, env["sent"][-1]


def test_unchanged_update_while_es_down_is_flagged_not_success(env):
    _seed_es_success(env["world"])
    env["es"]["down"] = True
    state, hook = _unchanged_update(env)
    assert state["last_run_status"] == "auto_published_with_flags"
    assert state["last_run_warnings"] == ["es_unreachable"]
    assert state["es_state"] == "unavailable"
    assert hook["event"] == "ingest.completed" and hook["status"] == "auto_published_with_flags"


def test_unchanged_update_with_es_up_stays_success(env):
    _seed_es_success(env["world"])
    state, hook = _unchanged_update(env)
    assert state["last_run_status"] == "auto_published"
    assert state["last_run_warnings"] == []
    assert state["es_state"] == "ok"
    assert hook["event"] == "ingest.completed" and hook["status"] == "auto_published"


def test_unchanged_update_after_es_returns_goes_back_to_ok(env):
    _seed_es_success(env["world"], chunks=7)
    env["es"]["down"] = True
    _unchanged_update(env)
    env["es"]["down"] = False
    state, hook = _unchanged_update(env)
    assert state["last_run_status"] == "auto_published"
    assert state["last_run_warnings"] == []
    assert state["es_state"] == "ok"
    latest = store.get_recent_es_attempts(env["world"], 1)[0]
    assert latest["chunks"] == 7 and latest["indexed"] is None
    assert hook["status"] == "auto_published"


def test_es_down_after_light_rebuild_in_the_same_update_is_unavailable(env, monkeypatch):
    """同じ回の軽い作り直しで ES へ書けた後、ES に届かなくなったら、画面は本文検索を使えない状態を出す。"""
    _seed_es_success(env["world"])
    marker = env["dmd"] / ".rag_sig"
    marker.write_text(marker.read_text(encoding="utf-8") + ";simulated-version-bump", encoding="utf-8")

    def _index_world(world, content_sig=None, **kw):
        env["es"]["down_at_next_check"] = True
        return {"available": True, "error": None, "indexed": 1, "chunks": 1}
    monkeypatch.setattr(build, "index_world", _index_world)
    state, hook = _unchanged_update(env)
    assert state["last_run_status"] == "auto_published_with_flags"
    assert state["last_run_warnings"] == ["es_unreachable"]
    assert state["es_state"] == "unavailable"
    assert hook["status"] == "auto_published_with_flags"


def test_es_returns_after_many_unreachable_updates_keeps_the_last_success_notices(env):
    """届かない更新が多く続いた後に ES が戻っても、前の成功の記録の注意（本文の読み取りの失敗など）を引き継ぐ。"""
    _seed_es_success(env["world"], chunks=7, rag_degraded_by_reason={"empty_text": 2})
    for _ in range(21):
        run_id = store.start_ingest_run(env["world"])["id"]
        store.finish_ingest_run(run_id, status="auto_published_with_flags", extraction_snapshot={
            "changed": False, "flags": [{"doc": None, "action": "warn", "reason": "es_unreachable"}],
            "es": {"available": False, "error": None}})
    state, _hook = _unchanged_update(env)
    assert state["es_state"] == "ok"
    latest = store.get_recent_es_attempts(env["world"], 1)[0]
    assert latest["chunks"] == 7 and latest["rag_degraded_by_reason"] == {"empty_text": 2}
    assert state["es_notice_stage"]["rag_degraded_by_reason"] == {"empty_text": 2}
