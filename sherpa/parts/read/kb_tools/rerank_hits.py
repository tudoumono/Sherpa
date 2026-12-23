"""es_search の hybrid の結果の再ランキング（既定では動かない）。
設計: docs/proposals/2026-12-23-AI接続先とモデルの割り当て.md「4. 再ランキングの比較」

守ること: 候補はサーバーの検索結果だけを使い、送る直前に範囲・管理者の除外・秘匿・公開中の索引を確かめ直して本文を取り直す。
できなければ元の順位のまま、理由を結果の `rerank` に出す。
"""
from __future__ import annotations

import time

from .... import es_priority, es_query, layer as layer_mod, mcp_context, path_rules, scope as scope_mod
from ....es import reading
from ....ingest import text_kind
from ....scope_infer import ancestor_scopes
from . import base

ALWAYS_ENV = "SHERPA_MCP_RERANK"  # `always` で、`rerank` の指定が無い対象の検索に毎回かける（比較の試験用）
CANDIDATES_MAX = 100  # 1 回に送る候補の上限。残りは元の順のまま後ろに置く
_TIMEOUT_SEC = 30.0
_RESERVE_SEC = 5.0  # 並べ替えの後に本文を組み立てる時間


def requested(args: dict) -> bool:
    if isinstance(args.get("rerank"), bool):  # 明示した指定は `always` より優先する
        return args["rerank"]
    ctx = mcp_context.current()
    return ctx.get(ALWAYS_ENV).strip().lower() == "always" and not mcp_context.is_check()


def apply(q: str, world: str, sp, layer, deadline: float | None, exact: list, fetched) -> None:
    """`fetched`（hit_search の取得結果）を並べ替え、実行の有無・件数・時間・理由を `fetched.rerank` に残す。`sp` は `path_prefix` で狭めた後の範囲。"""
    from .... import rerank
    skipped = ("exact" if exact else "not_hybrid" if fetched.mode_used != "hybrid" or fetched.degrade_reason
               else "too_few_hits" if len(fetched.hits) < 2 else None)
    if skipped:
        fetched.rerank = {"status": "skipped", "reason": skipped}
        return
    started = time.monotonic()
    head = fetched.hits[:CANDIDATES_MAX]
    mark = {"status": "applied", "candidates": len(head)}
    try:
        texts, reason = _candidate_texts(world, sp, layer, head)
        if reason:
            raise rerank.Unavailable(reason)
        timeout = _TIMEOUT_SEC if deadline is None else min(_TIMEOUT_SEC, deadline - time.monotonic() - _RESERVE_SEC)
        if timeout <= 0:
            raise rerank.Unavailable("deadline")
        order = rerank.rank(base._redact(q), [base._redact(t) for t in texts], timeout=timeout)
    except rerank.Unavailable as exc:
        mark.update(status="failed", reason=exc.reason)
    else:
        _reorder(fetched, order, path_rules.rules_for(world))
    fetched.rerank = {**mark, "elapsed_ms": int((time.monotonic() - started) * 1000)}


def _key(row: dict) -> tuple:
    """ヒットと ES の文書の照合。chunk_id の無い行単位の断片は行番号で照合する。"""
    return (row.get("doc_id"), row["chunk_id"], None) if row.get("chunk_id") else (row.get("doc_id"), None, row.get("line"))


def _clause(hit: dict) -> dict:
    doc = {"term": {"doc_id": hit["doc_id"]}}
    if hit.get("chunk_id"):
        return {"bool": {"filter": [doc, {"term": {"chunk_id": hit["chunk_id"]}}]}}
    return {"bool": {"filter": [doc, {"term": {"line": hit.get("line")}}],
                     "must_not": [{"exists": {"field": "chunk_id"}}]}}


def _candidate_texts(world: str, sp, layer, hits: list) -> tuple[list, str | None]:
    """候補の本文を、範囲と除外のフィルタを付けて取り直す。`(本文, 使えない理由)`。
    ヒットの本文は語の一致が短い抜粋・意味の一致が全文なので、そのままでは同じ条件で比べられない。
    """
    from ....publication import sources
    rules = path_rules.rules_for(world)
    stale = sources.excluded(world)
    if stale is None or any(h.get("chunk_id") is None and h.get("line") is None for h in hits):
        return [], "candidates_unavailable"
    filters = es_priority.scope_filters(rules, sp)
    if layer_filter := layer_mod.es_filter(layer):
        filters.append(layer_filter)
    filters.append({"bool": {"should": [_clause(h) for h in hits], "minimum_should_match": 1}})
    body = {"size": len(hits), "_source": ["doc_id", "chunk_id", "line", "text", "vector_text"],
            "query": {"bool": {"filter": filters}}}
    try:
        res, failed = reading.published_search(world, lambda: (es_query.run_search(world, body), None))
        rows = [] if failed else [h["_source"] for h in res["hits"]["hits"]]
    except Exception as exc:  # 検索の失敗は種類だけを記録し、元の順位で続ける
        base._log.warning("再ランキングの候補を取り直せませんでした（%s）", es_query.classify_exception(exc))
        return [], "candidates_unavailable"
    if failed:
        return [], "candidates_unavailable"
    scope_paths = rules.extend_scope(sp)
    found = {_key(row): row for row in rows if _allowed(row.get("doc_id"), rules, scope_paths, stale)}
    texts = []
    for hit in hits:
        row = found.get(_key(hit)) or {}
        # 行の束で当たったヒットは、束の本文が候補
        texts.append((hit.get("row_group_chunk_ids") and row.get("vector_text")) or row.get("text"))
    # 1 件でも確かめられなければ、欠けた候補で順位を作らない
    return (texts, None) if all(isinstance(t, str) and t.strip() for t in texts) else ([], "candidates_changed")


def _allowed(doc_id, rules, scope_paths, stale) -> bool:
    return (isinstance(doc_id, str) and scope_mod.in_scope(doc_id, scope_paths) and not rules.excluded(doc_id)
            and not text_kind.is_sensitive_doc_id(doc_id) and stale.isdisjoint([doc_id, *ancestor_scopes(doc_id)]))


def _reorder(fetched, order: list, rules) -> None:
    """ヒットと対になる列を同じ順に並べ替える。`hit_ranks` は元の順位のまま運ぶ（前後の比較用）。管理者の優先は先頭に保つ。"""
    order = [*order, *range(len(order), len(fetched.hits))]
    order.sort(key=lambda i: not rules.priority(fetched.hits[i]["doc_id"]))
    # score は親返しが予算を配る順に使う。新しい順位と逆転させない
    fetched.hits = [{**fetched.hits[i], "score": 1 / pos} for pos, i in enumerate(order, 1)]
    fetched.hit_ranks = [fetched.hit_ranks[i] for i in order]
    fetched.valid_es_hits = [fetched.valid_es_hits[i] for i in order]
