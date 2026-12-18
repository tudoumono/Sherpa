"""ES 検索の探す対象（層）フィルタ（`es.search.search`/`search_knn_only(layer=...)`・
docs/archive/2026-08-29-調べ方ブロック.md §3.4）の単体テスト。

実 ES 不要（`_req`/`available`/`embeddings` をモックし、送信クエリボディの `filter` 節だけを検証する）。
"""
from __future__ import annotations

import _fresh_import as FI   # noqa: E402   # import-time 固定 env 定数の実プロセス検証
from sherpa.es import base, indices, search
from sherpa import scope_sel

# `classify_document` 確定値（`branch=="source"`＝code）で絞る（ext membership ではない・
# `sherpa.layer.es_filter` 参照・grep/agentic と同じ判定に揃える・§7 裁定10）。
_CODE_TERMS = {"term": {"branch": "source"}}
_DOCS_MUST_NOT = {"bool": {"must_not": {"term": {"branch": "source"}}}}


def _capture_req(monkeypatch):
    captured: dict = {}

    def fake_req(method, path, body=None, **kw):
        if path.startswith("/_alias/"):
            return {}
        captured["body"] = body
        return {"hits": {"hits": []}}

    monkeypatch.setattr(base, "available", lambda: True)
    monkeypatch.setattr(base, "_req", fake_req)
    return captured


def _bm25_bool(body: dict) -> dict:
    """`search()` の BM25 クエリの `bool`（`must`/`filter`）節。"""
    return body["query"]["bool"]


# ===== search()（BM25・vector=False で埋め込みを一切呼ばない経路）=====

def test_search_layer_omitted_or_both_adds_no_ext_filter(monkeypatch):
    captured = _capture_req(monkeypatch)
    search.search("v1", "q", k=5, vector=False, scope_paths=scope_sel.ALL)
    flt = _bm25_bool(captured["body"])["filter"]
    assert flt == []   # scope_paths も layer も無指定なら filter は空のまま（既存挙動と完全同一）
    captured2 = _capture_req(monkeypatch)
    search.search("v1", "q", k=5, vector=False, layer="both", scope_paths=scope_sel.ALL)
    assert _bm25_bool(captured2["body"])["filter"] == []


def test_search_layer_code_adds_terms_membership_filter(monkeypatch):
    captured = _capture_req(monkeypatch)
    search.search("v1", "q", k=5, vector=False, layer="code", scope_paths=scope_sel.ALL)
    flt = _bm25_bool(captured["body"])["filter"]
    assert _CODE_TERMS in flt


def test_search_layer_docs_adds_must_not_filter(monkeypatch):
    captured = _capture_req(monkeypatch)
    search.search("v1", "q", k=5, vector=False, layer="docs", scope_paths=scope_sel.ALL)
    flt = _bm25_bool(captured["body"])["filter"]
    assert _DOCS_MUST_NOT in flt


def test_search_scope_and_layer_filters_combine_with_and_semantics(monkeypatch):
    """範囲×層の組み合わせ: 両方指定すると `filter` 配列に両方の節が並ぶ（ES の filter は AND）。"""
    captured = _capture_req(monkeypatch)
    search.search("v1", "q", k=5, vector=False, scope_paths=["設計"], layer="code")
    flt = _bm25_bool(captured["body"])["filter"]
    assert {"terms": {"scopes": ["設計"]}} in flt
    assert _CODE_TERMS in flt
    assert len(flt) == 2


def test_search_scope_only_no_layer_leaves_ext_filter_absent(monkeypatch):
    captured = _capture_req(monkeypatch)
    search.search("v1", "q", k=5, vector=False, scope_paths=["設計"])
    flt = _bm25_bool(captured["body"])["filter"]
    assert flt == [{"terms": {"scopes": ["設計"]}}]


def test_search_layer_only_no_scope_leaves_scope_filter_absent(monkeypatch):
    captured = _capture_req(monkeypatch)
    search.search("v1", "q", k=5, vector=False, layer="docs", scope_paths=scope_sel.ALL)
    flt = _bm25_bool(captured["body"])["filter"]
    assert flt == [_DOCS_MUST_NOT]


# ===== search_knn_only()（純 kNN・E2a）=====

def _stub_embeddings(monkeypatch):
    from sherpa import embeddings
    ec = {"provider": "openai", "model": "text-embedding-3-small", "dim": 3}
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: ec)
    monkeypatch.setattr(indices, "_index_meta_read", lambda w, idx=None: (indices._index_meta(w), False))  # 読み取りの失敗種別は差し替えた `_index_meta` の値から
    monkeypatch.setattr(indices, "_index_meta", lambda world: {
        "embed_provider": "openai", "embed_model": "text-embedding-3-small", "dim": 3,
        "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID, "quant": embeddings.ES_VECTOR_QUANT})
    monkeypatch.setattr(embeddings, "embed", lambda texts, c, **kw: [[0.1, 0.2, 0.3]])


def test_search_knn_only_layer_code_adds_terms_filter(monkeypatch):
    captured = _capture_req(monkeypatch)
    _stub_embeddings(monkeypatch)
    search.search_knn_only("v1", "q", k=5, layer="code", scope_paths=scope_sel.ALL)
    flt = captured["body"]["knn"]["filter"]
    assert _CODE_TERMS in flt


def test_search_knn_only_layer_omitted_matches_current_behavior(monkeypatch):
    captured = _capture_req(monkeypatch)
    _stub_embeddings(monkeypatch)
    search.search_knn_only("v1", "q", k=5, scope_paths=scope_sel.ALL)
    assert captured["body"]["knn"]["filter"] == []


# ===== es_search の方式（hybrid／keyword／vector）=====

def test_search_mode_query_shapes(monkeypatch):
    """hybrid は BM25 と kNN を別々に投げる（kNN は query-level knn）・keyword は BM25 だけ・vector は knn だけ。"""
    bodies: list = []

    def fake_req(method, path, body=None, **kw):
        if path.startswith("/_alias/"):
            return {}
        bodies.append(body)
        return {"hits": {"hits": []}}

    monkeypatch.setattr(base, "available", lambda: True)
    monkeypatch.setattr(base, "_req", fake_req)
    _stub_embeddings(monkeypatch)
    search.search("v1", "q", k=5, scope_paths=scope_sel.ALL)
    bm25, knn = bodies[-2], bodies[-1]
    assert bm25["query"]["bool"]["must"] == [search._keyword_clause("q")]
    assert "highlight" in bm25
    assert "knn" in knn["query"] and "highlight" not in knn
    bodies.clear()
    search.search("v1", "q", k=5, vector=False, scope_paths=scope_sel.ALL)
    q = bodies[-1]["query"]["bool"]
    assert len(bodies) == 1 and q["must"] == [search._keyword_clause("q")] and "should" not in q
    search.search_knn_only("v1", "q", k=5, scope_paths=scope_sel.ALL)
    assert "knn" in bodies[-1] and "query" not in bodies[-1]


def test_search_hybrid_marks_keyword_match(monkeypatch):
    """hybrid で kNN だけに当たったヒットは keyword_match:false・BM25 のみの経路は全件 true。"""
    _stub_embeddings(monkeypatch)
    monkeypatch.setattr(base, "available", lambda: True)

    def hit(i):
        return {"_id": str(i), "_source": {"doc_id": f"{i}.md", "text": "t"}, "_score": 1.0}

    def fake_req(m, p, body=None, **kw):
        if body.get("_source") is False:  # kNN だけのヒットへの語の一致の追加照会（当たらない）
            return {"hits": {"hits": []}}
        q = body["query"]
        return {"hits": {"hits": [hit(1)] if "bool" in q else [hit(2)]}}

    monkeypatch.setattr(base, "_req", fake_req)
    hits, _ = search.search("v1", "q", k=5, scope_paths=scope_sel.ALL)
    assert {h["doc_id"]: h["keyword_match"] for h in hits} == {"1.md": True, "2.md": False}
    hits, _ = search.search("v1", "q", k=5, vector=False, scope_paths=scope_sel.ALL)
    assert all(h["keyword_match"] is True for h in hits)
