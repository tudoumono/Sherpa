"""検索（BM25・kNN・完全一致）と、ヒットの整形。"""
from __future__ import annotations

import os

from .. import embeddings, es_priority, mcp_context, path_rules, scope_sel
from .. import layer as layer_mod
from ..scope_infer import ancestor_scopes
from .. import es_publish
from ..es_query import classify_exception as _classify_query_exception
from ..es_query import run_search as _search_req
from ..publication import sources
from . import base, embed_keep, rag_chunks, reading


# `search()` が ES へ送る size の上限（資料検索のヒット数の既定 `parts.read.kb_tools.base.MAX_HITS` を下回らない固定値）
_ES_SEARCH_K_MAX = 50


# 検索の質問の埋め込みの総期限（秒）。env `SHERPA_SEARCH_EMBED_TIMEOUT_SEC`（1〜120・不正は既定）。過ぎたら BM25 だけで続ける（`query_embed_failed`）。取り込みの埋め込みの再送は変えない
_SEARCH_EMBED_TIMEOUT_DEFAULT = 10.0
_SEARCH_EMBED_TIMEOUT_MIN = 1.0
_SEARCH_EMBED_TIMEOUT_MAX = 120.0

# BM25 の対象欄と重み。本文 `text` が最も重く、見出し系（`labels`＝項目名など・`region_context`＝見出し・シート名）は控えめに足す。`tie_breaker` は複数欄に当たった文書をわずかに押し上げる
_BM25_FIELDS = ("text", "labels", "region_context")
_BM25_FIELD_BOOSTS = {"text": 1.0, "labels": 0.3, "region_context": 0.3}
_BM25_TIE_BREAKER = 0.1


# `search()` のハイブリッドにおける BM25(keyword) 対 kNN(vector) の配分（0.0＝vector 寄り〜1.0＝keyword 寄り・0.5＝boost キーを書かない）
_HYBRID_WEIGHT = 0.5


def _exclude_stale(filters: list, excluded: frozenset[str]) -> None:
    """上位 k 件に絞る前に、原本と展開された子孫をまとめて除く。"""
    if not excluded:
        return
    paths = sorted(excluded)
    # terms 一節あたりの既定の上限に合わせる。
    clauses = []
    for i in range(0, len(paths), 65536):
        batch = paths[i:i + 65536]
        clauses.extend([{"terms": {"doc_id": batch}}, {"terms": {"scopes": batch}}])
    filters.append({"bool": {"must_not": clauses}})


def chunk_ids_for_parent(world: str, doc_id: str, parent_ids: list, *, limit: int = 5000) -> list[str] | None:
    """同じ親の断片ID一覧。該当なしは空、取得不能・不完全な応答は None。"""
    ids = [p for p in parent_ids if isinstance(p, str) and p]
    if not ids:
        return []
    excluded = sources.excluded(world)
    if excluded is None or doc_id in excluded or not base.available():
        return None
    if excluded and not excluded.isdisjoint(ancestor_scopes(doc_id)):
        return None
    body = {"size": limit, "_source": ["chunk_id"],
            "query": {"bool": {"filter": [{"term": {"doc_id": doc_id}}, {"terms": {"parent_id": ids}}]}}}
    try:
        res, failed = reading.published_search(world, lambda: (_search_req(world, body), None))
        if failed:
            return None
        chunks = [hit["_source"]["chunk_id"] for hit in res["hits"]["hits"]]
    except Exception as exc:
        base._log.warning("周辺の断片を取得できませんでした（%s）", _classify_query_exception(exc))
        return None
    return chunks if all(isinstance(cid, str) and cid for cid in chunks) else None


def _search_embed_timeout_s(system_settings: dict | None = None) -> float:
    """検索の質問の埋め込みの総期限（秒）。env `SHERPA_SEARCH_EMBED_TIMEOUT_SEC` が範囲外・数値でなければ既定。"""
    saved = (system_settings or {}).get("search_embed_timeout_s")
    if type(saved) in (int, float) and _SEARCH_EMBED_TIMEOUT_MIN <= saved <= _SEARCH_EMBED_TIMEOUT_MAX:
        return saved
    raw = os.environ.get("SHERPA_SEARCH_EMBED_TIMEOUT_SEC", "").strip()
    try:
        v = float(raw)
    except ValueError:
        return _SEARCH_EMBED_TIMEOUT_DEFAULT
    return v if _SEARCH_EMBED_TIMEOUT_MIN <= v <= _SEARCH_EMBED_TIMEOUT_MAX else _SEARCH_EMBED_TIMEOUT_DEFAULT


def _embed_query(q: str, ec: dict, world: str):
    """検索の質問 1 件の埋め込み。総期限（`_search_embed_timeout_s`）内に取れなければ None。`es_priority.prioritized` の中では同じ質問を 1 回しか埋め込まない。"""
    context = mcp_context.current()
    if ec.get("provider") == "openai" and context.get(mcp_context.CHECK_PAID_ENV, "1") != "1":
        raise mcp_context.CheckEmbeddingBlocked("paid_embedding_blocked")
    expected = context.get(mcp_context.CHECK_EMBED_ENV)
    if expected and expected != mcp_context.check_embed_id(ec):
        raise mcp_context.CheckEmbeddingBlocked("embedding_target_changed")
    infinity = ec.get("provider") == "infinity"
    texts, ec = embed_keep.with_refs(q, ec) if infinity else ([q], ec)
    vectors = es_priority.embed_memo(q, ec, world, lambda: embeddings.embed(texts, ec, world=world, deadline_s=ec.get("search_deadline_s", _search_embed_timeout_s())))
    if infinity and vectors and not embed_keep.refs_match(ec.get("index_refs"), vectors[1:]):
        base._log.warning("es_index.search: 索引を作ったときと同じモデルと確かめられないため、意味検索を使いません（world=%s）", world)
        raise embed_keep.EmbedModelMismatch(world)
    return vectors


def _query_vector(q: str, ec: dict, world: str, meta: dict, system_settings: dict | None) -> tuple[list | None, str | None]:
    """質問のベクトル（ES へ渡す形）か、使えない理由。Infinity は、索引を作ったときと中身の違うモデルなら `vector_feature_mismatch`。"""
    ec = {**ec, "search_deadline_s": _search_embed_timeout_s(system_settings)}
    if ec.get("provider") == "infinity":
        ec["index_refs"] = meta.get("embed_refs")
    try:
        qv = _embed_query(q, ec, world)
    except embed_keep.EmbedModelMismatch:
        return None, "vector_feature_mismatch"
    qb = embeddings.vector_to_es_bytes(qv[0]) if qv else None
    return qb, "query_embed_failed" if qb is None else None


def _keyword_clause(q: str) -> dict:
    """本文＋見出し系の欄を引く BM25 の節（本文が最も重い）。"""
    return {"multi_match": {"query": q, "type": "best_fields", "tie_breaker": _BM25_TIE_BREAKER,
                            "fields": [f"{f}^{_BM25_FIELD_BOOSTS[f]}" for f in _BM25_FIELDS]}}


def _keyword_highlight() -> dict:
    """当たった欄を知るためのハイライト（一致した欄だけが応答に出る）。"""
    return {"fields": {f: {"fragment_size": 240 if f == "text" else 120, "number_of_fragments": 1}
                       for f in _BM25_FIELDS}}


def _matched_fields(highlight) -> list:
    """ハイライトの応答から、語が当たった欄を `_BM25_FIELDS` の順で返す。"""
    if not isinstance(highlight, dict):
        return []
    return [f for f in _BM25_FIELDS if highlight.get(f)]


def _mark_keyword_all(hits: list) -> list:
    for h in hits:
        h["keyword_match"] = True
    return hits


def _as_row_group_hit(hit: dict, src: dict, exact: list | None = None) -> dict:
    """意味検索で当たった表の行・本文のまとまりの先頭を、まとまりの本文・範囲に差し替える（`chunk_id` は先頭のまま）。
    `exact` があれば、その識別子を持つ行の chunk_id を `row_group_exact_chunk_ids` に残す（先頭の行の識別子で当たった場合は先頭も含む）。
    """
    group = src.get("row_group")
    vector_text = src.get("vector_text")
    if not isinstance(group, dict) or not isinstance(vector_text, str) or not vector_text:
        return hit
    hit["text"] = vector_text
    if isinstance(group.get("locator"), dict):
        hit["locator"] = group["locator"]
    if isinstance(group.get("chunk_ids"), list):
        hit["row_group_chunk_ids"] = group["chunk_ids"]
    rows = src.get("row_group_identifier_rows")
    if exact and isinstance(rows, list):
        wanted = set(exact)
        matched = [r["chunk_id"] for r in rows
                   if isinstance(r, dict) and isinstance(r.get("chunk_id"), str) and wanted.intersection(rag_chunks._str_list(r.get("values")))]
        if matched:
            hit["row_group_exact_chunk_ids"] = matched
    return hit


def _parse_hits(res: dict, vector: bool = False, exact: list | None = None) -> list:
    """ES の応答をヒットの形にする。`vector=True`（kNN の応答）は表の行・本文のまとまりをまとまりの本文で返す（`exact` は `_as_row_group_hit` へ渡す）。"""
    out = []
    for h in res.get("hits", {}).get("hits", []):
        src = h.get("_source", {})
        full = src.get("text", "")
        frag = (h.get("highlight", {}).get("text") or [full])[0]
        hit = {"doc_id": src.get("doc_id"), "line": src.get("line"),
               "text": frag, "score": h.get("_score"), "ext": src.get("ext")}
        if h.get("highlight", {}).get("text"):
            hit["highlight_fragment"] = True  # text は原本の行に合わない断片
        matched = _matched_fields(h.get("highlight"))
        if matched:
            hit["matched_fields"] = matched  # 語が当たった欄（text／labels／region_context）
        # 抽出来歴・rag_chunks 由来メタを表示用にそのまま渡す（無ければ付けない）。`parent_id` は親返しが読む
        for k in ("extraction_method", "confidence", "has_conflicts", "chunk_id", "locator",
                  "previous_chunk_id", "next_chunk_id", "parent_id", "logical_record_id", "section_path"):
            if src.get(k) is not None:
                hit[k] = src[k]
        out.append(_as_row_group_hit(hit, src, exact) if vector else hit)
    return out


def _fuse_hybrid(bm25_res: dict, knn_res: dict, k: int, exact: list | None = None) -> list:
    """BM25 と kNN の ES 応答を RRF（`fused_search.fuse_rrf`）で融合し、`_parse_hits` の形で上位 k 件を返す。
    重みは `_HYBRID_WEIGHT`（keyword）と残り（vector）を合計 2.0 に配分（0.5＝対等＝各 1.0）。score は RRF の点数。
    `keyword_match` はここでは BM25 の上位に出たか（kNN だけのヒットは `_mark_keyword_matches` が語の一致で付け直す）。本文・ハイライトは BM25 側を優先し、kNN だけのヒットは kNN 側の本文（ハイライトなし）。`engine_ranks` に融合前の順位を残す。
    """
    from ..parts.read.fused_search import fuse_rrf  # fused_search は ES の部品を import する＝呼び出し時に読む

    raw: dict = {}
    per_engine: dict = {"keyword": [], "vector": []}
    for engine, res in (("keyword", bm25_res), ("vector", knn_res)):
        for h in res.get("hits", {}).get("hits", []):
            raw.setdefault(h["_id"], h)
            per_engine[engine].append({"key": h["_id"], "doc_id": h["_id"], "path": "", "snippet": ""})
    weights = {"keyword": _HYBRID_WEIGHT * 2.0, "vector": (1.0 - _HYBRID_WEIGHT) * 2.0}
    out = []
    for m in fuse_rrf(per_engine, weights, k):
        hit = _parse_hits({"hits": {"hits": [raw[m["doc_id"]]]}}, vector="vector" in m["sources"], exact=exact)[0]
        hit["score"] = m["score"]
        hit["keyword_match"] = "keyword" in m["sources"]
        hit["engine_ranks"] = dict(m["sources"])
        hit["_es_id"] = m["doc_id"]          # `_mark_keyword_matches` が使って取り除く
        out.append(hit)
    return out


def _mark_keyword_matches(world: str, query: str, hits: list) -> list:
    """融合の結果のうち BM25 の上位に出なかったヒットについて、語が一致するか（本文・見出し系の欄のどれかに当たるか）を ES に問い合わせて `keyword_match`・`matched_fields` を付け直す。
    問い合わせに失敗したら一致の有無が分からない＝`keyword_match` を None にする（False＝語を含まない、と見せない）。
    """
    es_ids = {id(h): h.pop("_es_id", None) for h in hits}
    ids = [es_ids[id(h)] for h in hits if not h.get("keyword_match") and es_ids[id(h)]]
    if not ids:
        return hits
    body = {"size": len(ids), "_source": False, "highlight": _keyword_highlight(),
            "query": {"bool": {"filter": [{"ids": {"values": ids}}], "must": [_keyword_clause(query)]}}}
    try:
        matched = {h["_id"]: _matched_fields(h.get("highlight"))
                   for h in _search_req(world, body).get("hits", {}).get("hits", [])}
    except Exception:
        return [{**h, "keyword_match": None} if not h.get("keyword_match") else h for h in hits]
    for h in hits:
        if not h.get("keyword_match") and es_ids[id(h)] in matched:
            h["keyword_match"] = True
            if matched[es_ids[id(h)]]:
                h["matched_fields"] = matched[es_ids[id(h)]]
    return hits


_EXACT_MAX_VALUES = 20
_EXACT_VALUE_MAX_CHARS = 256


def normalize_exact(exact) -> list:
    """`es_search` の `exact`（文字列または配列）を、空白を除いた重複の無い文字列の並びにする（個数・長さの上限を超えた分は捨てる）。"""
    items = [exact] if isinstance(exact, str) else list(exact) if isinstance(exact, (list, tuple)) else []
    out = [v.strip() for v in items if isinstance(v, str)]
    return list(dict.fromkeys(v for v in out if v and len(v) <= _EXACT_VALUE_MAX_CHARS))[:_EXACT_MAX_VALUES]


def _exact_filter(exact: list, row_group: bool = False) -> dict:
    """識別子の完全一致（keyword の terms）。チャンクに出る識別子の全役割、またはそのレコードが定義している識別子のどちらかに一致すれば当たる。
    `row_group=True`（kNN 用・ベクトルはまとまりの先頭にしか無い）は、先頭が持つ構成行の識別子の集合（`row_group_identifier_values`）にも当たる。
    """
    should = [{"terms": {"identifier_values": exact}}, {"terms": {"record_identity_values": exact}}]
    if row_group:
        should.append({"terms": {"row_group_identifier_values": exact}})
    return {"bool": {"should": should, "minimum_should_match": 1}}


def search_exact(world: str, exact: list, scope_paths=None, k: int = 20, layer=None,
                 k_ceiling: int | None = None, _prio_only: bool | None = None) -> tuple[list, str | None]:
    """識別子の完全一致だけで引く（本文検索を使わない）。`exact` は `normalize_exact` 済みの値。
    そのレコードが定義している識別子（`record_identity_values`）に当たるチャンクを先に並べる。範囲・層のフィルタは `search()` と同じ。
    返値 `(hits, degrade_reason|None)`（`search()` と同じ形・全ヒットに `keyword_match` を付ける）。
    """
    if not exact or scope_sel.is_none(scope_paths):  # 未選択は共有資料を引かない
        return [], None
    excluded = sources.excluded(world)
    if excluded is None or not base.available():
        return [], "es_unavailable"
    rules = path_rules.rules_for(world)
    k = max(1, min(k, k_ceiling if k_ceiling is not None else _ES_SEARCH_K_MAX))
    if _prio_only is None:
        return reading.published_search(world, lambda: es_priority.prioritized(
            rules, lambda only: search_exact(world, exact, scope_paths, k, layer, k_ceiling, only), k))
    flt = [_exact_filter(exact), *es_priority.scope_filters(rules, scope_paths, _prio_only)]
    _exclude_stale(flt, excluded)
    lfilt = layer_mod.es_filter(layer)
    if lfilt:
        flt.append(lfilt)
    body = {"size": k, "query": {"bool": {"filter": flt, "should": [{"terms": {"record_identity_values": exact}}]}}}
    try:
        return _mark_keyword_all(_parse_hits(_search_req(world, body))), None
    except Exception as exc:
        return [], _classify_query_exception(exc)


def search(world: str, query: str, scope_paths=None, k: int = 20, settings: dict | None = None,
          vector: bool = True, layer=None, k_ceiling: int | None = None, exact: list | None = None,
          _prio_only: bool | None = None, *, allow_keyword=False) -> tuple[list, str | None]:
    """検索。`vector=True` かつ埋め込み設定があれば kNN＋BM25 のハイブリッド、無ければ BM25。範囲フィルタ・graceful。
    `vector=False` は BM25 のみ（クエリ埋め込みを呼ばない・reason は常に None）。
    `k_ceiling`（省略可）: 呼び出し元が上限まで検証済みの `k` を渡す場合（`agentic_search.run_tool` の `es_search`）、`_ES_SEARCH_K_MAX` による再クランプを迂回してこちらを使う。
    `layer`（省略可・`"docs"|"code"|"both"`・既定 both）: `scopes` と同じ `filter` 節に `branch` の term／must_not フィルタを積む（`layer.es_filter`）。
    `exact`（省略可・`normalize_exact` 済み）: 識別子の完全一致で先に絞ってから本文で順位付けする（BM25・kNN の両方に同じフィルタを掛ける）。
    BM25 は本文に加え、見出し系の欄（`labels`・`region_context`）も本文より軽い重みで引き、語が当たった欄を `matched_fields` に示す。質問の埋め込みは総期限（`_search_embed_timeout_s`）内に取れなければ `query_embed_failed` で BM25 だけにする。
    各ヒットに `keyword_match`（語が一致したか）を付ける。hybrid は BM25 の上位に出たヒットは True、kNN だけで出たヒットは語の一致を問い合わせて付ける（問い合わせの失敗は None＝不明）・BM25 のみの経路は全件 True。
    返値 `(hits, degrade_reason|None)`（`search_knn_only()` と同じ形）。degrade 時も BM25 の hits をそのまま返す（reason は「hybrid でなく BM25 だけになった理由」の注記）。`es_unavailable`／クエリ空は `[]`。
    degrade_reason: `es_unavailable`／`embedding_not_configured`（埋め込み未設定）／`embedding_cloud_unavailable`／`vector_feature_mismatch`（索引の埋め込み素性が現在の設定と不一致＝再索引待ち）／`query_embed_failed`／`hybrid_query_failed`（hybrid が失敗し BM25 は成功）／`es_query_failed`（BM25 も失敗・一時的。時間切れ・一部の分割の失敗・索引の素性を読めないときもこれ）／`es_query_rejected`（BM25 も失敗・クエリ不備）。`fused_search.DEGRADE_REASONS` と同一集合（増やすときは両方直す）。
    reason は呼び出し元が tool result 経由で思考の流れ（UI）へ表示する。
    """
    q = (query or "").strip()
    if not q or scope_sel.is_none(scope_paths):  # 未選択は共有資料を引かない
        return [], None
    excluded = sources.excluded(world)
    if excluded is None or not base.available():
        return [], "es_unavailable"
    rules = path_rules.rules_for(world)
    k = max(1, min(k, k_ceiling if k_ceiling is not None else _ES_SEARCH_K_MAX))
    if _prio_only is None:
        return reading.published_search(world, lambda: es_priority.prioritized(
            rules, lambda only: search(world, query, scope_paths, k, settings, vector, layer, k_ceiling, exact, only, allow_keyword=allow_keyword), k))
    flt = es_priority.scope_filters(rules, scope_paths, _prio_only)  # 選択 prefix のいずれかを含む doc に限定＋管理者の除外（＋優先の下だけ）
    _exclude_stale(flt, excluded)
    lfilt = layer_mod.es_filter(layer)
    if lfilt:
        flt.append(lfilt)
    knn_flt = flt + [_exact_filter(exact, row_group=True)] if exact else flt  # kNN だけ、まとまりの構成行の識別子にも当てる
    if exact:
        flt.append(_exact_filter(exact))
    bm25 = {"size": k, "query": {"bool": {"must": [_keyword_clause(q)], "filter": flt}},
           "highlight": _keyword_highlight()}
    # `cfg()` と `cloud_selected_but_unavailable()` を同じ system_settings スナップショットで呼ぶ（kill-switch 有効時は読まない）
    sys_s = base._embed_system_settings_snapshot() if vector else None
    meta, meta_failed = reading.index_meta_read(world) if vector else (None, False)  # 次元は索引のメタを正にする（検索の経路で Ollama へ測りに行かない）
    ec = embeddings.cfg(base._settings(settings), system_settings=sys_s, probe=False, index_dim=(meta or {}).get("dim")) if vector else None
    reason = None
    if vector and (ec is None or ec.get("dim") is None):
        reason = es_publish.no_embedding_reason(ec, meta_failed, sys_s)  # 未設定・次元不明＝BM25 だけで検索した（注記のみ・失敗ではない）
        if reason == "es_query_failed" and not allow_keyword:
            return [], reason  # 索引のメタを読めない＝埋め込み未設定とは別の障害
        if reason == "embedding_cloud_unavailable":
            base._log.warning("es_index.search: 埋め込みの接続先が使えず world=%s は BM25 のみへ降格しました", world)
        ec = None
    if ec and meta is None:
        if not allow_keyword:
            return [], "es_query_failed"
        ec, reason = None, "es_query_failed"
    same = bool(ec) and es_publish.embed_feature_matches(ec, meta)
    if ec and not same:
        # 索引のベクトル素性が現在の埋め込み設定と合わない（再索引待ち）。kNN は打てないので BM25 のみへ縮退し、クエリ埋め込みも呼ばない。理由を返して静かな縮退にしない
        reason = "vector_feature_mismatch"
    if same:  # 索引のベクトル素性が一致する時だけ kNN
        qb, reason = _query_vector(q, ec, world, meta, sys_s)  # 通信の失敗・モデルの不一致は理由を付けて BM25 へ
        if qb is not None:
            # ① BM25（ハイライト付き）を先に引く。失敗は kNN を打たず BM25 失敗の reason で返す
            try:
                bm25_res = _search_req(world, bm25)
            except Exception as exc:
                return [], _classify_query_exception(exc)
            # ② kNN（同じ k・num_candidates。filter は exact だけ構成行の識別子にも当てる）
            knn_clause = {"knn": {"field": "embedding", "query_vector": qb, "k": k,
                                  "num_candidates": max(50, k * 5), "filter": knn_flt}}
            try:
                knn_res = _search_req(world, {"size": k, "query": knn_clause})
            except Exception:
                # kNN だけの失敗は BM25 の結果をそのまま返す（hits は空にならない＝`es_query_failed` とは別の reason）
                return _mark_keyword_all(_parse_hits(bm25_res)), "hybrid_query_failed"
            # ③ アプリ側で RRF 融合（設計: docs/design/rag.md「融合検索（RRF）」）④ kNN だけで出たヒットにも語が一致するかを付け直す
            return _mark_keyword_matches(world, q, _fuse_hybrid(bm25_res, knn_res, k, exact)), None
    try:
        return _mark_keyword_all(_parse_hits(_search_req(world, bm25))), reason
    except Exception as exc:
        # BM25 自体も失敗＝hits 空を最優先の理由で説明する
        return [], _classify_query_exception(exc)


def search_knn_only(world: str, query: str, scope_paths=None, k: int = 20,
                    settings: dict | None = None, layer=None, k_ceiling: int = 50,
                    exact: list | None = None, _prio_only: bool | None = None) -> tuple[list, str | None]:
    """純 kNN 検索（BM25 を混ぜない・fused_search の vector エンジン用）。`search()` は kNN＋BM25 のハイブリッド固定のため、engines=["vector"] 単独用に top-level `knn` のみのクエリを発行する。
    返値 `(hits, degrade_reason|None)`。hits は `_parse_hits` 形 `{doc_id, line, text, score, ext}`。
    degrade_reason: es_unavailable／embedding_not_configured／embedding_cloud_unavailable／vector_feature_mismatch／query_embed_failed／es_query_failed（一時的）／es_query_rejected（クエリ不備）（`parts/read/fused_search.py` の `DEGRADE_REASONS` と同一・増やすときは両方直す）。
    `embedding_cloud_unavailable`（明示選択したクラウドが解決できない）は、`embedding_not_configured`（クラウドを選んでいない通常の未設定）と区別する。
    `layer`（省略可）: `search()` と同じ探す対象フィルタ。`k_ceiling`（省略可・既定 50）: `k` の上限（`search()` と同じく、上限まで検証済みの呼び出し元が引き上げる）。`exact`（省略可）: `search()` と同じ識別子の完全一致フィルタ。
    """
    q = (query or "").strip()
    if not q or scope_sel.is_none(scope_paths):  # 未選択は共有資料を引かない
        return [], None
    excluded = sources.excluded(world)
    if excluded is None or not base.available():
        return [], "es_unavailable"
    rules = path_rules.rules_for(world)
    k = max(1, min(k, k_ceiling))
    if _prio_only is None:
        return reading.published_search(world, lambda: es_priority.prioritized(
            rules, lambda only: search_knn_only(world, query, scope_paths, k, settings, layer, k_ceiling, exact, only), k))
    # `cfg()` と `cloud_selected_but_unavailable()` を同じ system_settings スナップショットで呼ぶ（`search()` と同じ）
    sys_s = base._embed_system_settings_snapshot()
    meta, meta_failed = reading.index_meta_read(world)  # 次元は索引のメタを正にする（検索の経路で Ollama へ測りに行かない）
    ec = embeddings.cfg(base._settings(settings), system_settings=sys_s, probe=False, index_dim=(meta or {}).get("dim"))
    if ec is None or ec.get("dim") is None:
        return [], es_publish.no_embedding_reason(ec, meta_failed, sys_s)
    if meta is None:
        return [], "es_query_failed"  # 索引の素性を読めない＝ベクトル設定の不一致とは別の障害
    if not es_publish.embed_feature_matches(ec, meta):
        return [], "vector_feature_mismatch"  # 索引素性ズレ
    qb, reason = _query_vector(q, ec, world, meta, sys_s)
    if qb is None:
        return [], reason
    flt = es_priority.scope_filters(rules, scope_paths, _prio_only)  # `search()` と同一の範囲フィルタ
    _exclude_stale(flt, excluded)
    lfilt = layer_mod.es_filter(layer)
    if lfilt:
        flt.append(lfilt)
    if exact:
        flt.append(_exact_filter(exact, row_group=True))  # ベクトルはまとまりの先頭にしか無い＝構成行の識別子にも当てる
    # 候補数（num_candidates）は変えない
    body = {"size": k,
            "knn": {"field": "embedding", "query_vector": qb, "k": k,
                    "num_candidates": max(50, min(k * 3, k + 50) * 5), "filter": flt}}
    try:
        return _parse_hits(_search_req(world, body), vector=True, exact=exact), None
    except Exception as exc:
        return [], _classify_query_exception(exc)
