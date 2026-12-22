"""埋め込み設定の参照・ハイブリッド検索・親返し。"""
from __future__ import annotations

import urllib.error

import pytest
from _es_index_meta import _EC, _doc, _index_env, _path_rules_without_db

from sherpa import corpus_docs, embeddings, es_publish, scope_sel
from sherpa.es import base as es_base
from sherpa.es import build, indices, search
from sherpa.es import rag_chunks as es_rag_chunks
from tests._replace_row import offline_row

# ---- kill-switch（SHERPA_DISABLE_EMBED）・クラウド選択・system_settings スナップショット ----

def _boom_get_system_settings():
    raise AssertionError("SHERPA_DISABLE_EMBED 有効時に system_settings を読んではいけない")


def test_disable_embed_never_reads_system_settings(monkeypatch):
    monkeypatch.setenv("SHERPA_DISABLE_EMBED", "1")
    monkeypatch.setattr("sherpa.store.get_system_settings", _boom_get_system_settings)
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(indices, "_alias_targets", lambda w: [])
    monkeypatch.setattr(corpus_docs, "world_documents", lambda w, **kw: [])
    monkeypatch.setattr(indices, "ensure_index", lambda w, dim=None, emeta=None: True)
    monkeypatch.setattr(es_base, "_req", lambda m, path, *args, **kw: [] if path.startswith("/_cat/indices/") else {"hits": {"hits": []}})
    assert build.index_world("w", row=offline_row("w")).get("error") is None
    assert search.search("w", "query", scope_paths=scope_sel.ALL) == ([], "embedding_not_configured")
    assert search.search_knn_only("w", "query", scope_paths=scope_sel.ALL) == ([], "embedding_not_configured")


def test_index_world_fails_before_delete_when_cloud_selected_but_unavailable(monkeypatch):
    monkeypatch.setattr(es_base, "available", lambda: True)
    delete_calls = []
    monkeypatch.setattr(es_publish, "delete_world", lambda w: delete_calls.append(w) or True)
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: None)
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: True); r = build.index_world("w", row=offline_row("w"))
    assert {key: r[key] for key in ("available", "indexed", "chunks", "error")} == {
        "available": True, "indexed": 0, "chunks": 0, "error": "embedding_cloud_unavailable"}
    assert r["embed_metrics"] == {
        "available": False, "unavailable_reason": "embedding_cloud_unavailable"}
    assert delete_calls == []


def test_index_world_does_not_abort_when_real_embed_call_fails_with_cloud_selected(monkeypatch, tmp_path):
    """設定の段階で解決できたクラウドの埋め込みが実際に失敗しても、資料フォルダ全体は打ち切らない（全部ベクトル無しで入れる）。"""
    bulk = _index_env(monkeypatch, [_doc("a.md", branch="office")], read=lambda w, d: "本文", ec=_EC, tmp_path=tmp_path)
    monkeypatch.setattr(embeddings, "embed", lambda texts, ec, **kw: None)
    r = build.index_world("w", row=offline_row("w"))
    assert r.get("error") is None and r["vectors_missing"] == 1 and r["embed_degraded"] is True
    assert [b["vector_status"] for b in bulk.bodies] == ["missing"]


def test_index_world_still_graceful_when_embed_fails_and_cloud_never_selected(monkeypatch, tmp_path):
    bulk = _index_env(monkeypatch, [_doc("a.md", branch="office")], read=lambda w, d: "本文", ec=_EC, tmp_path=tmp_path)
    delete_calls = []
    monkeypatch.setattr(es_publish, "delete_world", lambda w: delete_calls.append(w) or True)
    monkeypatch.setattr(embeddings, "embed", lambda texts, ec, **kw: None)
    assert build.index_world("w", row=offline_row("w")).get("error") is None
    assert delete_calls == []                                    # 古い索引は消さず、新しい物理索引へ入れて付け替える
    assert len(bulk.bodies) == 1


def test_search_knn_only_distinguishes_cloud_unavailable_from_not_configured(monkeypatch):
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: None)
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: True)
    assert search.search_knn_only("w", "query", scope_paths=scope_sel.ALL) == ([], "embedding_cloud_unavailable")
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)
    assert search.search_knn_only("w", "query", scope_paths=scope_sel.ALL) == ([], "embedding_not_configured")


def test_search_knn_only_reacts_to_embed_algo_mismatch(monkeypatch):
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: {
        "provider": "openai", "model": "m", "dim": 3})
    monkeypatch.setattr(indices, "_index_meta_read", lambda w, idx=None: ({
        "embed_provider": "openai", "embed_model": "m", "dim": 3,
        "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID, "quant": embeddings.ES_VECTOR_QUANT}, False))
    monkeypatch.setattr(embeddings, "embed", lambda qs, ec, world=None, **kw: [[0.1, 0.2, 0.3]])
    monkeypatch.setattr(es_base, "_req", lambda *a, **k: {"hits": {"hits": []}})
    assert search.search_knn_only("w", "query", scope_paths=scope_sel.ALL)[1] is None
    monkeypatch.setattr(indices, "_index_meta_read", lambda w, idx=None: ({
        "embed_provider": "openai", "embed_model": "m", "dim": 3, "embed_algo": "old-algo-v0"}, False))
    assert search.search_knn_only("w", "query", scope_paths=scope_sel.ALL) == ([], "vector_feature_mismatch")


@pytest.mark.parametrize("call", [
    lambda: search.search_knn_only("w", "query", scope_paths=scope_sel.ALL)[1],
    lambda: search.search("w", "query", scope_paths=scope_sel.ALL)[1],
    lambda: build.index_world("w", row=offline_row("w"))["error"],
], ids=["search_knn_only", "search", "index_world"])
def test_one_system_settings_snapshot_shared_by_cfg_and_cloud_check(monkeypatch, call):
    """`store.get_system_settings()` は 1 回だけ読み、`cfg()` と `cloud_selected_but_unavailable()` へ
    同じオブジェクトを渡す（別々に読むと admin 更新で判定が食い違いうる）。"""
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(es_base, "_req", lambda *a, **k: {"hits": {"hits": []}})
    sentinel = {"cloud_provider": "openai"}
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    read_calls = []

    def _spy():
        read_calls.append(1)
        return sentinel

    monkeypatch.setattr("sherpa.store.get_system_settings", _spy)
    seen = []

    def _fake_cfg(settings=None, *, system_settings=None, **_):
        seen.append(system_settings)
        return None

    def _fake_unavailable(system_settings=None):
        seen.append(system_settings)
        return True

    monkeypatch.setattr(embeddings, "cfg", _fake_cfg)
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", _fake_unavailable)
    assert call() == "embedding_cloud_unavailable"
    assert read_calls == [1]
    assert seen and all(s is sentinel for s in seen)


# ---- search: hybrid / 素性不一致 ----

_HYBRID_META = {"embed_provider": "openai", "embed_model": "m", "dim": 3}


def test_search_hybrid_failure_with_bm25_success_is_hybrid_query_failed(monkeypatch):
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: dict(
        provider="openai", model="m", dim=3))
    monkeypatch.setattr(embeddings, "embed", lambda texts, ec, **kw: [[0.1, 0.2, 0.3]])
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)

    def _fake_req(method, path, body=None, **kw):
        if method == "GET" and path.endswith("/_mapping"):
            return {"idx": {"mappings": {"_meta": {
                **_HYBRID_META, "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID, "quant": embeddings.ES_VECTOR_QUANT}}}}
        if method == "POST" and path.endswith("/_search"):
            inner = (body or {}).get("query", {})
            if "knn" in inner:                          # hybrid の kNN 側のリクエスト
                raise RuntimeError("hybrid query failed (dimension mismatch etc.)")
            return {"hits": {"hits": [{"_source": {"doc_id": "a.md", "line": 1, "text": "hit"}, "_score": 1.0}]}}
        return {}

    monkeypatch.setattr(es_base, "_req", _fake_req)
    hits, reason = search.search("w", "query", scope_paths=scope_sel.ALL)
    assert reason == "hybrid_query_failed"
    assert hits and hits[0]["doc_id"] == "a.md"


def _mismatch_search_env(monkeypatch, *, meta, bm25_fails=False):
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(embeddings, "cfg",
                        lambda settings=None, **kw: {"provider": "openai", "model": "m", "dim": 3})
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)
    embed_calls = []

    def _embed(texts, ec, **kw):
        embed_calls.append(texts)
        raise AssertionError("query embedding must not be called on feature mismatch")
    monkeypatch.setattr(embeddings, "embed", _embed)

    def _fake_req(method, path, body=None, **kw):
        if method == "GET" and path.endswith("/_mapping"):
            return {"idx": {"mappings": {"_meta": meta}}}
        if method == "POST" and path.endswith("/_search"):
            if bm25_fails:
                raise urllib.error.URLError("bm25 failed")
            return {"hits": {"hits": [{"_source": {"doc_id": "a.md", "line": 1, "text": "hit"}, "_score": 1.0}]}}
        return {}
    monkeypatch.setattr(es_base, "_req", _fake_req)
    return embed_calls


@pytest.mark.parametrize("meta", [
    {"embed_provider": "azure", "embed_model": "m", "dim": 3},
    {"embed_provider": "openai", "embed_model": "m2", "dim": 3},
    {"embed_provider": "openai", "embed_model": "m", "dim": 1536},
    {},
])
def test_search_vector_feature_mismatch_reports_reason_keeps_bm25_and_skips_embed(monkeypatch, meta):
    embed_calls = _mismatch_search_env(monkeypatch, meta=meta)
    hits, reason = search.search("w", "query", scope_paths=scope_sel.ALL)
    assert reason == "vector_feature_mismatch"
    assert hits and hits[0]["doc_id"] == "a.md"
    assert embed_calls == []


def test_search_vector_false_never_reports_feature_mismatch(monkeypatch):
    embed_calls = _mismatch_search_env(monkeypatch, meta={"embed_provider": "azure", "embed_model": "m", "dim": 3})
    monkeypatch.setattr(embeddings, "cfg",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("cfg must not be called")))
    hits, reason = search.search("w", "query", vector=False, scope_paths=scope_sel.ALL)
    assert reason is None and hits and embed_calls == []


def test_search_embedding_unresolved_keeps_existing_reason_not_mismatch(monkeypatch):
    _mismatch_search_env(monkeypatch, meta={"embed_provider": "azure", "embed_model": "m", "dim": 3})
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: None)
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: True)
    assert search.search("w", "query", scope_paths=scope_sel.ALL)[1] == "embedding_cloud_unavailable"
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)
    assert search.search("w", "query", scope_paths=scope_sel.ALL)[1] == "embedding_not_configured"


def test_search_feature_mismatch_with_bm25_failure_prefers_es_query_failed(monkeypatch):
    _mismatch_search_env(monkeypatch, meta={"embed_provider": "openai", "embed_model": "m", "dim": 8},
                         bm25_fails=True)
    assert search.search("w", "query", scope_paths=scope_sel.ALL) == ([], "es_query_failed")


def test_degrade_vocabulary_includes_new_reasons():
    from sherpa.parts.read import fused_search
    assert "vector_feature_mismatch" in fused_search.DEGRADE_REASONS
    assert "hybrid_query_failed" in fused_search.DEGRADE_REASONS


@pytest.mark.parametrize("weight", [0.5, 0.8])
def test_search_hybrid_rrf_weight_follows_hybrid_weight(monkeypatch, weight):
    """BM25 だけの文書と kNN だけの文書が同順位のとき、重みの大きい側が上に来る（0.5＝対等）。"""
    monkeypatch.setattr(search, "_HYBRID_WEIGHT", weight)
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(indices, "_index_meta_read", lambda w, idx=None: ({
        **_HYBRID_META, "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID, "quant": embeddings.ES_VECTOR_QUANT}, False))
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: dict(
        provider="openai", model="m", dim=3))
    monkeypatch.setattr(embeddings, "embed", lambda qs, ec, world=None, **kw: [[0.1, 0.2, 0.3]])

    def hit(i):
        return {"_id": i, "_source": {"doc_id": f"{i}.md", "text": "t"}, "_score": 1.0}

    def fake_req(method, path, body=None, **kw):
        inner = body["query"]
        return {"hits": {"hits": [hit("v" if "knn" in inner else "k")]}}

    monkeypatch.setattr(es_base, "_req", fake_req)
    hits, reason = search.search("w", "query", scope_paths=scope_sel.ALL)
    assert reason is None
    if weight == 0.5:
        assert hits[0]["score"] == hits[1]["score"]
    else:
        assert [h["doc_id"] for h in hits] == ["k.md", "v.md"] and hits[0]["score"] > hits[1]["score"]


# ---- 親返し ----

def test_rag_md_anchor_chunk_id_matches_and_rejects():
    assert es_rag_chunks.rag_md_anchor_chunk_id("<!-- chunk:rag-chunk:abc123 -->") == "rag-chunk:abc123"
    assert es_rag_chunks.rag_md_anchor_chunk_id("本文の行") is None
    assert es_rag_chunks.rag_md_anchor_chunk_id("<!-- chunk:c1 --> 余分な文字") is None
    assert es_rag_chunks.rag_md_anchor_chunk_id("") is None


def test_chunk_ids_for_parent(monkeypatch):
    monkeypatch.setattr(indices, "_alias_targets", lambda w: ["physical"])
    monkeypatch.setattr(es_base, "available", lambda: True)
    captured = {}

    def fake_req(method, path, body=None, **kw):
        captured.update(method=method, path=path, body=body)
        return {"hits": {"hits": [{"_source": {"chunk_id": "c1"}}, {"_source": {"chunk_id": "c2"}}]}}

    monkeypatch.setattr(es_base, "_req", fake_req)
    assert search.chunk_ids_for_parent("w", "a.docx", ["p1"]) == ["c1", "c2"]
    assert captured["method"] == "POST" and captured["path"].endswith("/_search")
    q = captured["body"]["query"]["bool"]["filter"]
    assert {"term": {"doc_id": "a.docx"}} in q and {"terms": {"parent_id": ["p1"]}} in q


def test_chunk_ids_for_parent_distinguishes_unavailable_from_empty(monkeypatch):
    monkeypatch.setattr(es_base, "available", lambda: False)
    calls = []
    monkeypatch.setattr(es_base, "_req", lambda *a, **k: calls.append(1) or {})
    assert search.chunk_ids_for_parent("w", "a.docx", ["p1"]) is None
    monkeypatch.setattr(es_base, "available", lambda: True)
    assert search.chunk_ids_for_parent("w", "a.docx", []) == []
    assert search.chunk_ids_for_parent("w", "a.docx", [None, "", 123]) == []
    assert calls == []

    def boom(*a, **k):
        raise RuntimeError("es down")

    monkeypatch.setattr(es_base, "_req", boom)
    assert search.chunk_ids_for_parent("w", "a.docx", ["p1"]) is None


def test_mapping_cannot_select_first_generation_when_alias_is_ambiguous(monkeypatch):
    response = {"old": {"mappings": {"_meta": {"generation": 1}}},
                "new": {"mappings": {"_meta": {"generation": 2}}}}
    monkeypatch.setattr(es_base, "_req", lambda *a, **kw: response)
    assert indices._index_meta_read("w") == (None, True)
    response.pop("old")
    assert indices._index_meta_read("w") == ({"generation": 2}, False)
