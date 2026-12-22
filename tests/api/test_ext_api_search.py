"""外部連携 API の検索と結果の網羅性。"""
from __future__ import annotations

import shutil
from contextlib import contextmanager
import pytest
from sherpa import documents, ext, store, worlds
from sherpa.es import base as es_base
from sherpa.parts.read import fused_search
from test_ext_api import (  # noqa: F401
    _audit_one,
    _audit_writer_running,
    _capabilities,
    _db,
    _doc,
    _h,
    _key,
    _raise,
    _search,
    _sfx,
    client,
)

# ===== POST /ext/v1/search =====

def test_search_unknown_scope_422():
    r = _search({"world": "v1", "query": "税", "scope_paths": ["no-such-scope-xyz"]},
                _key("badscope")["key"])
    assert r.status_code == 422, r.text


@pytest.mark.parametrize("patch, allowed, world, scope_in, scope_audited, status, outcome, reason", [
    # scope 検証の OSError は未処理例外にせず 503。要求された scope は検証前に正規化して監査に積む。
    ("scope_oserror", None, "v1", ["01_受付"], ["01_受付"], 503, "error", "unavailable"),
    # prefix は `_enforce_world_scope()`／`_resolve_world_or_error()`／registry 解決より前に積まれ、
    # 失敗リクエストの監査にも残る（未正規化入力は正規化後の値で残る）。
    ("none", ["v1"], "other-world-xyz", ["4期//サブ/"], ["4期//サブ"], 403, "deny", "world_not_allowed"),
    ("none", None, "no-such-world-xyz", ["4期//サブ/"], ["4期//サブ"], 404, "error", "not_found"),
    ("registry_down", None, "v1", ["4期//サブ/"], ["4期//サブ"], 503, "error", "unavailable"),
], ids=["scope_oserror_503", "scope_exclusion_403", "unknown_world_404", "registry_unreachable_503"])
def test_search_failure_audits_normalized_prefix(monkeypatch, patch, allowed, world, scope_in,
                                                 scope_audited, status, outcome, reason):
    if patch == "scope_oserror":
        monkeypatch.setattr(ext.search.scope_mod, "valid_scope_paths", _raise(
            OSError("simulated permission error during scope validation")))
    elif patch == "registry_down":
        monkeypatch.setattr(worlds, "resolve_external_world", _raise(
            worlds.ExternalResolverError("simulated registry outage")))
    extra = {} if allowed is None else {"allowed_worlds": allowed}
    key = _key("auditprefix", **extra)["key"]
    rid = f"probe-search-fail-{_sfx()}"

    r = _search({"world": world, "query": "x", "scope_paths": scope_in}, key, rid)
    assert r.status_code == status, r.text

    row = _audit_one(rid)
    assert row["detail"]["world"] == world
    assert row["detail"]["prefix"] == scope_audited
    assert row["detail"]["http_status"] == status
    assert row["outcome"] == outcome
    assert row["reason"] == reason


@pytest.mark.parametrize("target, attr, exc, call", [
    (worlds, "resolve_external_world", worlds.ExternalResolverError("simulated registry outage"),
     lambda k: _search({"world": "v1", "query": "x"}, k)),
    (worlds, "resolve_external_world", worlds.ExternalResolverError("simulated registry outage"),
     lambda k: _doc("v1", "a.md", k)),
    # fixtures/dev KB の FS 列挙の失敗と registry スナップショット取得の失敗は別経路・同じ 503。
    (worlds, "discover_fs_world_ids_strict", worlds.ExternalResolverError("simulated fs outage"),
     lambda k: _capabilities(k)),
    (store, "list_worlds_db", RuntimeError("simulated db outage"),
     lambda k: _capabilities(k)),
], ids=["search", "doc", "capabilities_fs", "capabilities_snapshot"])
def test_registry_unreachable_returns_503(monkeypatch, target, attr, exc, call):
    monkeypatch.setattr(target, attr, _raise(exc))
    assert call(_key("reg503")["key"]).status_code == 503


def test_search_registered_root_unreachable_returns_503(tmp_path):
    """登録済みだが参照先ディレクトリが無い（マウント外れ等）＝503（未登録の 404 とは区別）。"""
    wid = f"realbroken{_sfx()}"
    root = tmp_path / "root"
    root.mkdir()
    (root / "note.md").write_text("x", encoding="utf-8")
    store.upsert_world(wid, str(root))
    try:
        shutil.rmtree(root)
        r = _search({"world": wid, "query": "x"}, _key("rootunreach")["key"])
        assert r.status_code == 503, r.text
    finally:
        store.delete_world_row(wid)


def test_search_degraded_all_engines_down(monkeypatch):
    """ES/Neo4j 不可はエンジン単位の degraded（200）で返る（黙ってすり替えない）。"""
    from neo4j.exceptions import ServiceUnavailable

    monkeypatch.setattr(es_base, "available", lambda: False)

    class _RaiseCtx:
        def __enter__(self):
            raise ServiceUnavailable("down")

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(fused_search, "_neo4j_session", lambda: _RaiseCtx())

    r = _search({"world": "v1", "query": "税", "engines": ["keyword", "vector", "graph"]},
                _key("degrade")["key"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["hits"] == []
    assert body["engines_used"] == []
    assert {d["engine"]: d["reason"] for d in body["degraded"]} == {
        "keyword": "es_unavailable", "vector": "es_unavailable", "graph": "neo4j_unavailable"}


def test_search_filters_nonexistent_docs(monkeypatch):
    """削除直後の窓で ES 索引に古いまま残る doc_id は返さない（`documents.existing_rels` の実在フィルタ）。"""
    def _hit(rel):
        return {"key": rel, "doc_id": rel, "path": rel, "line": 1, "snippet": "s",
                "engine_score": 1.0, "judgement": None, "paths": None}

    monkeypatch.setattr(fused_search, "_search_keyword",
                        lambda world, query, sp, k, settings, layer=None: (
                            [_hit("real.md"), _hit("deleted.md")], None))
    monkeypatch.setattr(documents, "existing_rels",
                        lambda world, rels, **kw: {r for r in rels if r in {"real.md"}})

    r = _search({"world": "v1", "query": "x", "engines": ["keyword"]}, _key("realfilter")["key"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert {h["doc_id"] for h in body["hits"]} == {"real.md"}
    assert body["engines_used"] == ["keyword"]   # フィルタで減っても degrade 扱いにしない


def test_search_audit_written():
    issued = _key("audit")
    rid = f"probe-search-audit-{_sfx()}"
    r = _search({"world": "v1", "query": "税計算", "engines": ["keyword"]}, issued["key"], rid)
    assert r.status_code == 200, r.text

    row = _audit_one(rid, "actor_user_id, action, resource_type, resource_id, detail")
    assert row["actor_user_id"] == f"ext:{issued['id']}"
    assert row["resource_type"] == "ext_search"
    assert row["resource_id"] == "v1"
    assert row["detail"]["query"] == "税計算"
    assert row["detail"]["engines"] == ["keyword"]


# ===== search: coverage（未完了・打ち切りの申告）・graph_origin・degraded.detail・include_presumed =====

def _stub_engines(monkeypatch, graph_result, keyword_docs=()):
    """keyword は固定ヒット、graph は `run_impact` 相当の結果を実の `_graph_hits` で変換する（ES/Neo4j は使わない）。"""
    monkeypatch.setattr(documents, "existing_rels", lambda world, rels, **kw: {r for r in rels if r})
    monkeypatch.setattr(fused_search, "_search_keyword",
                        lambda world, query, sp, k, settings, layer=None: ([
                            {"key": d, "doc_id": d, "path": d, "line": 1, "snippet": "s",
                             "engine_score": 1.0, "judgement": None, "paths": None} for d in keyword_docs], None))
    seen = []

    def _graph(world, query, sp, k, depth=10, **kw):
        seen.append(kw)
        return fused_search._graph_hits(graph_result, k), None

    monkeypatch.setattr(fused_search, "_search_graph", _graph)
    return seen


_GRAPH_RESULT = {
    "items": [{"name": f"S{i}", "label": "Module", "category": "ソース", "path": f"s{i}.cbl",
               "trace": [], "evidence": []} for i in range(3)],
    "presumed": [],
    "coverage": {"complete": False, "limits": [{"kind": "depth", "stage": "impact"}], "omitted": None,
                 "depth": {"requested": 4, "truncated": True}},
}


def test_search_coverage_shape_and_graph_origin(monkeypatch):
    _stub_engines(monkeypatch, _GRAPH_RESULT, keyword_docs=["s0.cbl", "k.md"])
    r = _search({"world": "v1", "query": "x", "engines": ["keyword", "graph"], "k": 2}, _key("cov")["key"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["coverage"] == {
        "keyword": {"complete": True, "requested_k": 2, "returned": 2, "omitted": None, "limits": []},
        "graph": {"complete": False, "requested_k": 2, "returned": 2, "omitted": 1,
                  "limits": [{"kind": "depth"}, {"kind": "result_cap"}],
                  "depth": {"requested": 4, "truncated": True}, "structural_count": 3, "presumed_count": 0},
        "fused": {"requested_k": 2, "returned": 2, "omitted_by_cut": 1},
    }
    by = {h["doc_id"]: h for h in body["hits"]}
    assert by["s0.cbl"]["graph_origin"] == ["structure"] and set(by["s0.cbl"]["sources"]) == {"keyword", "graph"}
    assert "graph_origin" not in by["k.md"]
    assert all("detail" not in d for d in body["degraded"])


def test_search_overload_is_degraded_detail_without_coverage(monkeypatch):
    from sherpa.ingest.world_neo4j import GraphQueryOverloadError

    monkeypatch.setattr(documents, "existing_rels", lambda world, rels, **kw: {r for r in rels if r})

    @contextmanager
    def _session():
        yield object()

    monkeypatch.setattr(fused_search, "_neo4j_session", _session)
    monkeypatch.setattr(fused_search, "run_impact", _raise(GraphQueryOverloadError("timeout", world="v1")))
    r = _search({"world": "v1", "query": "x", "engines": ["graph"]}, _key("ovl")["key"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["degraded"] == [{"engine": "graph", "reason": "graph_query_failed", "detail": "timeout"}]
    assert "graph" not in body["coverage"] and body["engines_used"] == []


def test_search_include_presumed_default_unchanged_and_false_audited(monkeypatch):
    seen = _stub_engines(monkeypatch, {"items": [], "presumed": []})
    key = _key("presumed")["key"]
    rid = f"probe-presumed-default-{_sfx()}"
    assert _search({"world": "v1", "query": "x", "engines": ["graph"]}, key, rid).status_code == 200
    assert seen == [{}]  # 既定は今までの呼び方のまま
    detail = _audit_one(rid, "detail")["detail"]
    assert {"world", "query", "engines", "k", "depth", "layer", "prefix", "result_count", "degraded"} <= set(detail)
    assert "include_presumed" not in detail and "coverage_complete" not in detail  # 既定の要求の詳細は今と同じ

    rid = f"probe-presumed-false-{_sfx()}"
    assert _search({"world": "v1", "query": "x", "engines": ["graph"], "include_presumed": False},
                   key, rid).status_code == 200
    assert seen[-1] == {"include_presumed": False}
    assert _audit_one(rid, "detail")["detail"]["include_presumed"] is False


def test_search_audit_keeps_coverage_complete_only_when_incomplete(monkeypatch):
    _stub_engines(monkeypatch, _GRAPH_RESULT)
    rid = f"probe-cov-audit-{_sfx()}"
    assert _search({"world": "v1", "query": "x", "engines": ["graph"]}, _key("covaudit")["key"], rid).status_code == 200
    assert _audit_one(rid, "detail")["detail"]["coverage_complete"] == {"graph": False}


_SRC = {"doc_id": "s0.cbl", "file": "s0.cbl", "via": "call", "from_def": {"file": "s0.cbl", "key": None}}


def test_search_graph_edges_carry_via_rule_sources_and_paths_omitted(monkeypatch):
    """経路の辺に `via`・`rule`・`sources`・`sources_omitted`、5 本で切った経路に `paths_omitted`（根拠のない辺は今の形のまま）。"""
    edge = {"type": "INVOKES", "doc": "s0.cbl", "line": 3, "via": "call", "rule": "single_import",
            "sources": [{**_SRC, "line": 3, "rule": "single_import"}, {**_SRC, "line": 8, "rule": "single_import"}],
            "sources_overflow_count": 5}
    plain = {"type": "COPIES", "doc": "s0.cbl", "line": 1}
    result = {"items": [{"name": "S", "label": "Module", "category": "ソース", "path": "s0.cbl",
                         "trace": ["A", "B", "C"], "evidence": [edge, plain]} for _ in range(7)]
              + [{"name": "T", "label": "Module", "category": "ソース", "path": "t.cbl", "trace": [], "evidence": []}],
              "presumed": []}
    _stub_engines(monkeypatch, result)
    r = _search({"world": "v1", "query": "x", "engines": ["graph"], "k": 10}, _key("edges")["key"])
    assert r.status_code == 200, r.text
    by = {h["doc_id"]: h for h in r.json()["hits"]}
    assert len(by["s0.cbl"]["paths"]) == 5 and by["s0.cbl"]["paths_omitted"] == 2
    e0, e1 = by["s0.cbl"]["paths"][0]["edges"]
    assert e0 == {"type": "INVOKES", "doc": "s0.cbl", "line": 3, "via": "call", "rule": "single_import",
                  "sources": [{**_SRC, "line": 3, "rule": "single_import"}, {**_SRC, "line": 8, "rule": "single_import"}],
                  "sources_omitted": 5}
    assert e1 == plain
    assert "paths_omitted" not in by["t.cbl"]


def test_search_evidence_limit_range_passthrough_and_audit(monkeypatch):
    seen = _stub_engines(monkeypatch, {"items": [], "presumed": []})
    key = _key("evlimit")["key"]
    for bad in (-1, 11):
        assert _search({"world": "v1", "query": "x", "engines": ["graph"], "evidence_limit": bad}, key).status_code == 422
    rid = f"probe-evlimit-default-{_sfx()}"
    assert _search({"world": "v1", "query": "x", "engines": ["graph"]}, key, rid).status_code == 200
    assert seen == [{}] and "evidence_limit" not in _audit_one(rid, "detail")["detail"]  # 既定の要求は今と同じ
    rid = f"probe-evlimit-7-{_sfx()}"
    assert _search({"world": "v1", "query": "x", "engines": ["graph"], "evidence_limit": 7}, key, rid).status_code == 200
    assert seen[-1] == {"evidence_limit": 7} and _audit_one(rid, "detail")["detail"]["evidence_limit"] == 7
    assert _search({"world": "v1", "query": "x", "engines": ["graph"], "evidence_limit": 0}, key).status_code == 200


def test_ext_openapi_subset():
    r = client.get("/ext/v1/openapi.json", headers=_h(_key("openapi")["key"]))
    assert r.status_code == 200, r.text
    doc = r.json()

    assert set(doc["paths"].keys()) == {
        "/ext/v1/convert", "/ext/v1/search", "/ext/v1/capabilities", "/ext/v1/doc",
        "/ext/v1/methods", "/ext/v1/folders", "/ext/v1/doc/status", "/ext/v1/changes",
        "/ext/v1/codex/jobs", "/ext/v1/codex/jobs/{job_id}",
        "/ext/v1/codex/jobs/{job_id}/result", "/ext/v1/codex/jobs/{job_id}/cancel"}
    assert not any(p.startswith("/ext/v1/admin") for p in doc["paths"])

    def _collect_refs(obj, out: set) -> None:
        if isinstance(obj, dict):
            ref = obj.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
                out.add(ref.rsplit("/", 1)[1])
            for v in obj.values():
                _collect_refs(v, out)
        elif isinstance(obj, list):
            for v in obj:
                _collect_refs(v, out)

    refs: set = set()
    _collect_refs(doc["paths"], refs)
    schemas = doc["components"]["schemas"]
    assert refs, "search/convert のパスから schema 参照が1つも見つからない"
    assert refs <= set(schemas.keys()), f"dangling $ref: {refs - set(schemas.keys())}"

    assert doc["security"] == [{"ApiKeyAuth": []}]
    assert doc["components"]["securitySchemes"]["ApiKeyAuth"] == {
        "type": "apiKey", "in": "header", "name": "X-API-Key"}


# ===== search: depth・layer =====

def test_search_depth_and_layer_passthrough(monkeypatch):
    """`depth`/`layer` が `fused_search.search` まで素通しされ、省略時は既定（depth=10・layer=both）。"""
    captured = {}

    def _fake_search(world, query, engines=None, k=10, scope_paths=None, weights=None,
                     settings=None, depth=8, root=None, strict=False, layer=None):
        captured.update(depth=depth, layer=layer)
        return {"hits": [], "engines_used": [], "degraded": []}

    monkeypatch.setattr(fused_search, "search", _fake_search)
    key = _key("passthru")["key"]

    assert _search({"world": "v1", "query": "x", "depth": 3, "layer": "code"}, key).status_code == 200
    assert captured == {"depth": 3, "layer": "code"}

    assert _search({"world": "v1", "query": "x"}, key).status_code == 200
    assert captured["depth"] == fused_search.IMPACT_MAX_DEPTH == 10
    assert captured["layer"] == "both"


def test_search_depth_range_and_invalid_layer_422(monkeypatch):
    """`depth` の上限は外部 API 契約 12 を後退させない（0/13 は範囲外・9〜12 は受理）。不正 layer は 422。"""
    monkeypatch.setattr(fused_search, "search",
                        lambda *a, **kw: {"hits": [], "engines_used": [], "degraded": []})
    key = _key("depthrange")["key"]

    for extra in ({"depth": 0}, {"depth": 13}, {"layer": "bogus"}):
        r = _search({"world": "v1", "query": "x", **extra}, key)
        assert r.status_code == 422, (extra, r.text)
    for ok in (9, 10, 11, 12):
        r = _search({"world": "v1", "query": "x", "depth": ok}, key)
        assert r.status_code == 200, (ok, r.text)


def test_search_depth_reaches_run_impact(monkeypatch):
    """`fused_search.search` は差し替えず、`_search_graph`→`run_impact` の実配線で depth の最終到達値を見る。"""
    captured = {}

    def _fake_run_impact(session, term, world, aliasmap=None, scope_prefixes=None, depth=8, **kw):
        captured["depth"] = depth
        return {"items": [], "presumed": []}

    @contextmanager
    def _fake_session():
        yield object()

    monkeypatch.setattr(fused_search, "_neo4j_session", _fake_session)
    monkeypatch.setattr(fused_search, "run_impact", _fake_run_impact)

    r = _search({"world": "v1", "query": "x", "engines": ["graph"], "depth": 5}, _key("depthreach")["key"])
    assert r.status_code == 200, r.text
    assert captured["depth"] == 5


# ===== 範囲の指定（未指定は 422・全体は scope_all=true） =====

def test_ext_search_without_scope_is_422():
    r = client.post("/ext/v1/search", json={"world": "v1", "query": "税"}, headers=_h(_key("noscope")["key"]))
    assert r.status_code == 422, r.text
    assert "範囲" in r.text


def test_wait_rejects_new_external_search_before_engine_call(monkeypatch):
    from sherpa import update_wait
    key = _key("wait")["key"]
    monkeypatch.setattr(fused_search, "search", lambda *a, **kw: pytest.fail("search started"))
    with store._connect(autocommit=True) as c:
        c.execute("SELECT pg_advisory_lock(%s,%s)", (update_wait._NS, update_wait._GATE))
        response = _search({"world": "v1", "query": "sample", "scope_all": True}, key)
        assert response.status_code == 503
