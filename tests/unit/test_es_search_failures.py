"""全文検索の失敗を、空・部分結果・「語を含まない」・「ベクトル設定の不一致」に化けさせない単体テスト。
モックは外部境界（ES の `_req`・埋め込みの `embeddings`）だけ。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from sherpa import documents, embeddings; from sherpa.es import base, indices, search
from sherpa.parts.read import fused_search
from sherpa import scope_sel

_EC = {"provider": "ollama", "url": "http://127.0.0.1:11434", "model": "m", "dim": 3}
_META = {"embed_provider": "ollama", "embed_model": "m", "dim": 3,
         "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID, "quant": embeddings.ES_VECTOR_QUANT}


def _hit(cid, doc):
    return {"_id": cid, "_score": 1.0, "_source": {"doc_id": doc, "line": 1, "text": "本文", "chunk_id": cid}}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(base, "available", lambda: True)
    monkeypatch.setattr(indices, "_index_meta_read", lambda w, idx=None: (indices._index_meta(w), False))  # 読み取りの失敗種別は差し替えた `_index_meta` の値から
    monkeypatch.setattr(indices, "_index_meta", lambda w, idx=None: dict(_META))
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: dict(_EC))
    monkeypatch.setattr(base, "_embed_system_settings_snapshot", lambda: {})
    monkeypatch.setattr(search, "_embed_query", lambda q, ec, world: ([[0.1, 0.2, 0.3]], 1))
    monkeypatch.setattr(embeddings, "vector_to_es_bytes", lambda v: [1, 2, 3])


@pytest.mark.parametrize("partial", [{"timed_out": True}, {"_shards": {"total": 3, "failed": 1}}])
def test_timed_out_or_partial_response_is_a_failure_not_an_empty_result(env, monkeypatch, partial):
    """時間切れ・一部の分割の失敗で返った応答を、通常の（空・部分の）結果にしない。"""
    monkeypatch.setattr(base, "_req", lambda *a, **k: {"hits": {"hits": [_hit("c1", "a.md")]}, **partial})
    assert search.search("w", "質問", vector=False, scope_paths=scope_sel.ALL) == ([], "es_query_failed")
    assert search.search_exact("w", ["X1"], scope_paths=scope_sel.ALL) == ([], "es_query_failed")


def test_fused_search_does_not_report_a_partial_es_response_as_complete(env, monkeypatch):
    monkeypatch.setattr(base, "_req", lambda *a, **k: {"timed_out": True, "hits": {"hits": [_hit("c1", "a.md")]}})
    monkeypatch.setattr(documents, "existing_rels", lambda world, rels, **kw: set(rels))
    res = fused_search.search("w", "質問", engines=["keyword"], k=5, scope_paths=scope_sel.ALL)
    assert res["degraded"] == [{"engine": "keyword", "reason": "es_query_failed"}]
    assert "keyword" not in res["coverage"] and res["engines_used"] == [] and res["hits"] == []


def _hybrid_req(follow_up):
    """1 回目＝BM25（c1）、2 回目＝kNN（c2 が kNN だけで出る）、3 回目＝語の一致の追加照会（`follow_up`）。"""
    calls = []

    def req(method, path, body=None, **kw):
        if path.startswith("/_alias/"):
            return {}
        calls.append(body)
        if len(calls) == 1:
            return {"hits": {"hits": [_hit("c1", "a.md")]}}
        if len(calls) == 2:
            return {"hits": {"hits": [_hit("c2", "b.md")]}}
        return follow_up()

    return req


def test_failed_keyword_follow_up_leaves_keyword_match_unknown_not_false(env, monkeypatch):
    def boom():
        raise OSError("down")

    monkeypatch.setattr(base, "_req", _hybrid_req(boom))
    hits, reason = search.search("w", "質問", scope_paths=scope_sel.ALL)
    by = {h["doc_id"]: h for h in hits}
    assert reason is None and by["a.md"]["keyword_match"] is True
    assert by["b.md"]["keyword_match"] is None                      # 「語を含まない」と断定しない


def test_confirmed_non_match_is_still_false(env, monkeypatch):
    monkeypatch.setattr(base, "_req", _hybrid_req(lambda: {"hits": {"hits": []}}))
    by = {h["doc_id"]: h for h in search.search("w", "質問", scope_paths=scope_sel.ALL)[0]}
    assert by["b.md"]["keyword_match"] is False


def test_unreadable_index_meta_is_not_reported_as_vector_mismatch(env, monkeypatch):
    """索引の素性を読めなかったときは、設定の不一致（再索引待ち）ではなく ES の失敗として返す。"""
    monkeypatch.setattr(indices, "_index_meta_read", lambda w, idx=None: (indices._index_meta(w), False))  # 読み取りの失敗種別は差し替えた `_index_meta` の値から
    monkeypatch.setattr(indices, "_index_meta", lambda w, idx=None: None)
    monkeypatch.setattr(base, "_req", lambda *a, **k: {"hits": {"hits": []}})
    assert search.search("w", "質問", scope_paths=scope_sel.ALL) == ([], "es_query_failed")
    assert search.search_knn_only("w", "質問", scope_paths=scope_sel.ALL) == ([], "es_query_failed")
    monkeypatch.setattr(indices, "_index_meta_read", lambda w, idx=None: (indices._index_meta(w), False))  # 読み取りの失敗種別は差し替えた `_index_meta` の値から
    monkeypatch.setattr(indices, "_index_meta", lambda w, idx=None: {})      # 読めて素性が空＝本当の不一致
    assert search.search_knn_only("w", "質問", scope_paths=scope_sel.ALL) == ([], "vector_feature_mismatch")


# ---- MCP は PostgreSQL へ行かない ----

def test_explicit_mode_that_cannot_run_returns_an_empty_result_with_the_reason(monkeypatch):
    """mode を明示した es_search は、埋め込みが使えなくても語の一致へ自動で切り替えない。省略した既定の hybrid だけが縮退する。"""
    from sherpa.parts.read.kb_tools import dispatch
    monkeypatch.setattr(documents, "existing_rels", lambda world, rels, **kw: set(rels))
    bm25 = [{"doc_id": "a.md", "line": 1, "text": "x", "ext": ".md"}]
    called = []
    monkeypatch.setattr(search, "search", lambda *a, **kw: called.append("search") or (bm25, "embedding_not_configured"))
    monkeypatch.setattr(search, "search_knn_only", lambda *a, **kw: called.append("knn") or ([], "embedding_not_configured"))

    def run(args):
        return dispatch.run_tool("es_search", {"query": "x", **args}, "w", scope_sel.ALL)[0]

    for mode in ("hybrid", "vector"):
        v = run({"mode": mode})
        assert v["hits"] == [] and v["mode_used"] == mode and v["degrade_reason"] == "embedding_not_configured"
    assert "search" in called and called.count("knn") == 1
    v = run({})                                                           # 省略（既定）は BM25 に縮退し、理由と方式を返す
    assert v["mode_used"] == "keyword" and v["degrade_reason"] == "embedding_not_configured" and v["hits"]


def test_old_index_is_blocked_until_matching_generation(env, monkeypatch):
    from sherpa.publication import binding

    requests = []
    monkeypatch.setattr(indices, "_alias_targets", lambda w: ["physical"])
    monkeypatch.setattr(base, "_req", lambda *a, **kw: requests.append(a[1]) or {"hits": {"hits": [_hit("a", "a.md")]}})
    with binding.select("w", {"slot": "A", "sig": "new"}):
        for sig in ("old", None, "new"):
            monkeypatch.setattr(indices, "_index_meta", lambda *a: {"content_sig": sig})
            hits, reason = search.search("w", "word", vector=False, scope_paths=scope_sel.ALL)
            if sig == "new":
                assert hits and not reason and requests == ["/physical/_search"]
            else:
                assert not hits and reason and not requests


def test_mcp_default_keeps_keyword_when_vector_metadata_unreadable(env, monkeypatch):
    from sherpa.parts.read.kb_tools import hit_search
    monkeypatch.setattr(indices, "_index_meta_read", lambda *a: (None, True))
    monkeypatch.setattr(base, "_req", lambda *a, **kw: {"hits": {"hits": [_hit("a", "a.md")]}})
    for mode in ({}, {"mode": "hybrid"}):
        hits, reason, used = hit_search._es_raw_hits(mode, "w", scope_sel.ALL, None, "word", 2)
        assert reason == "es_query_failed"
        assert bool(hits) == (not mode)
        assert used == ("hybrid" if mode else "keyword")


@pytest.mark.parametrize("targets", [["old", "new"], None])
def test_unresolved_published_index_cannot_mix_documents(env, monkeypatch, targets):
    from sherpa.publication import binding
    called = []
    monkeypatch.setattr(indices, "_alias_targets", lambda w: targets)
    monkeypatch.setattr(indices, "_index_meta", lambda *args: {"content_sig": "new"})
    monkeypatch.setattr(base, "_req", lambda *args, **kw: called.append(True))
    with binding.select("w", {"slot": "A", "sig": "new"}):
        hits, reason = search.search("w", "word", vector=False, scope_paths=scope_sel.ALL)
        assert not hits and reason == "es_query_failed" and not called


def test_vector_io_failure_does_not_hide_keyword_results(env, monkeypatch):
    from sherpa.parts.read import fused_search

    monkeypatch.setattr(indices, "_alias_targets", lambda w: ["physical"])
    monkeypatch.setattr(base, "_req", lambda *a, **kw: {"hits": {"hits": [_hit("a", "a.md")]}})
    monkeypatch.setattr(documents, "existing_rels", lambda world, rels, **kw: set(rels))

    def unavailable(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(search, "_embed_query", unavailable)
    result = fused_search.search("w", "word", scope_paths=scope_sel.ALL)
    assert result["engines_used"] == ["keyword"] and result["hits"]
    assert result["degraded"] == [{"engine": "vector", "reason": "es_query_failed"}]


@pytest.mark.parametrize("partial", [{"timed_out": True}, {"_shards": {"failed": 1}}, {"hits": {}},
                                     {"hits": {"hits": [{"_source": {}}]}}])
def test_parent_failure_keeps_child_reports_coverage_and_recovers(env, monkeypatch, tmp_path, partial):
    from sherpa import worlds
    from sherpa.ext.search import ExtSearchRes
    from sherpa.parts.read.kb_tools import dispatch

    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setattr(indices, "_alias_targets", lambda w: ["physical"])
    monkeypatch.setattr(documents, "existing_rels", lambda world, rels, **kw: set(rels))
    root = worlds.derived_rag_dir("w")
    root.mkdir(parents=True, exist_ok=True)
    (root / "a.docx.rag.md").write_text(
        "<!-- chunk:c1 -->\n本文\n<!-- chunk:c2 -->\n周辺\n<!-- chunk:c3 -->\n" + "z" * 300000,
        encoding="utf-8")
    hit = _hit("c1", "a.docx")
    hit["_source"].update(parent_id="p1", ext=".docx")
    parent = {"hits": {"hits": [hit, _hit("c2", "a.docx")]}}
    response = {**parent, **partial}

    def request(method, path, body=None, **kw):
        return response if body.get("_source") == ["chunk_id"] else {"hits": {"hits": [hit]}}

    monkeypatch.setattr(base, "_req", request)
    for issue, response in (("parent_lookup_failed", response),
                            ("parent_chunks_missing", {"hits": {"hits": []}}),
                            (None, parent)):
        out = fused_search.search("w", "本文", engines=["keyword"], scope_paths=scope_sel.ALL)
        api = ExtSearchRes(world="w", query="本文", **out)
        assert api.hits[0].context_issue == issue
        assert api.coverage.keyword.complete == (issue is None)
        assert api.hits[0].tier == ("chunk" if issue else "region")
        assert ("周辺" in api.hits[0].snippet) == (issue is None)
        view = dispatch.run_tool("es_search", {"query": "本文", "mode": "keyword"}, "w", scope_sel.ALL)[0]
        entry = view["hits"][0]
        assert "本文" in entry["text"]
        assert entry["tier"] == api.hits[0].tier
        assert bool(entry.get("parent_lookup_failed")) == (issue == "parent_lookup_failed")
        assert bool(entry.get("parent_chunks_unfetched")) == bool(issue)


def test_malformed_search_response_does_not_report_zero_hits(env, monkeypatch):
    monkeypatch.setattr(indices, "_alias_targets", lambda w: ["physical"])
    for res, reason in (({}, "es_query_rejected"),
                        ({"terminated_early": True, "hits": {"hits": []}}, "es_query_failed"),
                        ({"hits": {"hits": []}}, None)):
        monkeypatch.setattr(base, "_req", lambda *a, **k: res)
        assert search.search("w", "本文", scope_paths=scope_sel.ALL, vector=False) == ([], reason)
