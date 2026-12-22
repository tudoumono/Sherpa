"""変更なしの更新の ES の直し（`runs.unchanged_sync._repair_es`）: 張り直しの判定の間に ES の状態を確かめられない（時間切れ・接続の失敗・5xx・429・
索引が無い以外の 404）ときは作り直さず、注意つき（`es_unreachable`・`es: {available: false}`）で閉じる。索引が本当に無い（404 index_not_found）・
読めた上で印が違うときは今までどおり作り直す。見送った後に ES が戻ると、次の更新で作り直す。

ES の HTTP（`es.base._http`）だけを差し替える。回の記録は試験用の DB を使い、取り込みの画面と同じ `run_summary._run_state` で読む。
Neo4j とワールドの解決・Webhook の配送待ちへの保存は差し替え、作り直しの本体（`build.index_world`）は呼ばれたかだけを数える。
"""
from __future__ import annotations

import contextlib
import io
import json
import urllib.error
import uuid

import openpyxl
import pytest

from sherpa import corpus_docs, store, text_encoding, webhooks, worlds
from sherpa.es import base, build
from sherpa.ingest import world_neo4j
from sherpa.ingest.derived import publish
from sherpa.ingest.runs import change_sync, full_run, graph_reflect
from sherpa.routers.world_admin import run_summary
from tests._replace_row import offline_row, use_offline_rows


def _http_error(path, code, body=None):
    return urllib.error.HTTPError(path, code, "err", {}, io.BytesIO(json.dumps(body).encode()) if body else None)


def _index_not_found(path):
    return _http_error(path, 404, {"error": {"type": "index_not_found_exception"}, "status": 404})


class _Es:
    """1 つの索引（別名と物理索引）を持つ偽の ES。`fail` の path の一部に当たる要求は、その例外で失敗させる。`missing` なら索引も別名も無い。"""

    def __init__(self, world):
        self.alias = base._index(world)
        self.physical = self.alias + "-g1"
        self.meta: dict = {}
        self.fail: dict = {}
        self.missing = False

    def http(self, method, path, body=None, ndjson=False, timeout=None):
        for sub, exc in self.fail.items():
            if sub in path:
                raise exc
        p = path.split("?")[0]
        if p == "/":
            return {}
        if p.startswith("/_alias/"):
            if self.missing:
                raise _http_error(path, 404, {"error": f"alias [{self.alias}] missing", "status": 404})
            return {self.physical: {"aliases": {self.alias: {}}}}
        if p.startswith("/_cat/indices/"):
            return [] if self.missing else [{"index": self.physical}]
        if self.missing:
            raise _index_not_found(path)
        if method == "POST" and p.endswith("/_count"):
            return {"count": 0}
        if method == "GET" and p.endswith("/_count"):
            return {"count": 3}
        if method == "GET" and p.endswith("/_mapping"):
            return {self.physical: {"mappings": {"_meta": self.meta}}}
        return {"count": 0} if p.endswith("/_count") else {}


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
    world = f"esc{uuid.uuid4().hex[:10]}"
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
    es = _Es(world)
    monkeypatch.setattr(base, "_http", es.http)
    rebuilds = []

    def _index_world(world, content_sig=None, **kw):
        rebuilds.append(world)
        es.missing = False
        return {"available": True, "error": None, "indexed": 1, "chunks": 1}
    monkeypatch.setattr(build, "index_world", _index_world)
    monkeypatch.setattr(store, "list_webhook_keys_for_world", lambda w: [])
    run_id = store.start_ingest_run(world)["id"]
    store.finish_ingest_run(run_id, status="auto_published", extraction_snapshot={
        "changed": True, "es": {"available": True, "error": None, "chunks": 3, "indexed": 3}})
    return {"world": world, "es": es, "rebuilds": rebuilds}


def _unchanged_update(env):
    run_id = store.start_ingest_run(env["world"])["id"]
    assert change_sync.sync(env["world"], run_id=run_id, op="refresh")["status"] == "unchanged"
    return run_summary._run_state(env["world"])


_UNCONFIRMED = {
    "503": lambda p: _http_error(p, 503, {"error": {"type": "no_shard_available_action_exception"}, "status": 503}),
    "401": lambda p: _http_error(p, 401),
    "403": lambda p: _http_error(p, 403),
    "500": lambda p: _http_error(p, 500),
    "429": lambda p: _http_error(p, 429),
    "timeout": lambda p: TimeoutError("timed out"),
    "url_error": lambda p: urllib.error.URLError(ConnectionResetError(54, "Connection reset by peer")),
    "404_not_es": lambda p: _http_error(p, 404),
    "404_other": lambda p: _http_error(p, 404, {"error": {"type": "search_context_missing_exception"}, "status": 404}),
}


@pytest.mark.parametrize("kind", sorted(_UNCONFIRMED))
@pytest.mark.parametrize("path", ["/_count", "/_mapping", "/_alias/"])
def test_unconfirmed_es_state_is_not_rebuilt_and_not_recorded_as_ok(env, kind, path):
    env["es"].fail[path] = _UNCONFIRMED[kind](path)
    state = _unchanged_update(env)
    assert env["rebuilds"] == []
    assert state["last_run_status"] == "auto_published_with_flags"
    assert state["last_run_warnings"] == ["es_unreachable"]
    assert state["es_state"] == "unavailable"
    assert store.get_recent_es_attempts(env["world"], 1)[0]["available"] is False


def test_a_truly_missing_index_is_rebuilt(env):
    env["es"].missing = True
    state = _unchanged_update(env)
    assert env["rebuilds"] == [env["world"]]
    assert "es_unreachable" not in state["last_run_warnings"]


def test_a_readable_index_with_a_different_mark_is_rebuilt(env):
    env["es"].meta = {"content_sig": "older"}
    state = _unchanged_update(env)
    assert env["rebuilds"] == [env["world"]]
    assert "es_unreachable" not in state["last_run_warnings"]


def test_after_a_skipped_update_the_next_update_rebuilds_a_differing_mark_once_es_is_back(env):
    env["es"].meta = {"content_sig": "older"}
    env["es"].fail["/_count"] = _UNCONFIRMED["503"]("/_count")
    assert _unchanged_update(env)["last_run_warnings"] == ["es_unreachable"]
    assert env["rebuilds"] == []
    env["es"].fail.clear()
    state = _unchanged_update(env)
    assert env["rebuilds"] == [env["world"]]
    assert "es_unreachable" not in state["last_run_warnings"]

@pytest.mark.parametrize("path,response", [
    ("/_count", {"count": 0, "_shards": {"failed": 1}}),
    ("/_count", {"count": False}),
    ("/_count", {"timed_out": True, "count": 0}),
    ("/_mapping", {}),
    ("/_mapping", {"idx": {"mappings": {"_meta": []}}}),
    ("/_alias/", {}),
])
def test_unreadable_success_response_does_not_trigger_reindex(env, monkeypatch, path, response):
    es = env["es"]
    http = es.http
    monkeypatch.setattr(base, "_http", lambda method, p, *a, **kw: response if path in p else http(method, p, *a, **kw))
    assert _unchanged_update(env)["last_run_warnings"] == ["es_unreachable"]
    assert not env["rebuilds"]
