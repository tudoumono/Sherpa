"""検索の道具（ripgrep_search・es_search）。"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from .... import citations, grep_ocr, grep_tool, mcp_context, path_rules; from ....es import search
from ....ingest import text_kind
from . import base, hit_state, parent_return, rerank_hits

# `ripgrep_search` の tool result に載せる「打切りで探せていない文書」の件数上限（ツール結果のバイト予算を圧迫しないため）
_TRUNCATED_DOCS_MAX = 20
# 引用の抜粋（先頭 500 文字に一致行が無いとき一致行の前後から作る）のバイト上限
_QUOTE_MAX_BYTES = 500

# es_search の方式。hybrid は語の一致＋意味の近さ・keyword は語の一致だけ・vector は意味の近さだけ
_ES_MODES = ("hybrid", "keyword", "vector")
_ES_NO_SOURCE_NOTICE = "ソース（コード）は全文検索の索引に含まれない。ソースは ripgrep_search で探す"
# 意味検索（埋め込み）が使えず BM25 だけで返したことを示す縮退理由（`mode_used` を keyword にする）
_ES_VECTOR_FALLBACK_REASONS = frozenset({
    "embedding_not_configured", "embedding_cloud_unavailable", "vector_feature_mismatch",
    "query_embed_failed", "hybrid_query_failed"})


@dataclass
class _Fetched:
    """検索で取ったヒットと、結果の印を組むのに要る値。"""
    hits: list
    hit_ranks: list
    used_max_hits: int
    offset: int = 0  # ripgrep_search のみ意味を持つ（es_search は常に 0＝ページングしない）
    cap_reached: bool = False  # ヒット上限に達した（母集団の一部しか見ていない）
    degrade_reason: object = None
    excluded: dict = field(default_factory=lambda: {"not_current": 0, "unreadable": 0, "withheld": 0})  # es_search のみ（結果から除いたヒットの件数）
    mode_used: str | None = None
    es_hits: list = field(default_factory=list)
    valid_es_hits: list = field(default_factory=list)
    rerank: dict | None = None  # es_search のみ・再ランキングを求めた検索の実行結果（求めなければ None）
    body_hits: int = 0  # ripgrep_search のみ・本文の当たりの数（OCR の当たりは本文とは別の枠）
    ocr_pending: int | None = None  # ripgrep_search のみ・範囲の中で OCR が済んでいない画像を持つ文書の数


@dataclass
class _HitTemplate:
    """ヒットを出力の順に並べた枠と、親返しへ渡す束。"""
    template: list  # [("legacy", hit_view_dict) | ("rag", doc_id), ...]（出力順）
    rag_groups: dict
    rag_slot_index: dict  # doc_id -> template 内の予約位置（代表ヒットの位置）
    template_scores: list  # template と同じ並びの点数（呼び出しの記録だけが使う・結果には出さない）
    template_ranks: list  # template と同じ並びの元の順位（同上）
    template_span_start: list  # template と同じ並びの本文の先頭行番号（ripgrep_search の一致行の復元に使う）
    parent_cache: dict = field(default_factory=dict)


def _es_raw_hits(args: dict, world: str, sp_es, layer, q: str, used_max_hits: int) -> tuple[list, object, str]:
    """es_search の方式（hybrid・keyword・vector・exact）で ES に問い合わせ、`(ヒット, 縮退理由, 使った方式)` を返す。"""
    # `es.search.search()` は (hits, degrade_reason) を返す。reason は tool result に生値のまま載せ、各ループが `_degrade_result_node()` で思考ノードへ変換する。
    # `k_ceiling=MAX_HITS_ABS_MAX`（grep と共通の絶対上限）で es.search 側の env 由来の再クランプを迂回する
    # `mode`: hybrid（既定）／keyword（語の一致だけ）／vector（意味の近さだけ）。実際に使った方式を `mode_used` で返す
    mode = str(args.get("mode") or "").strip().lower()
    explicit = mode in _ES_MODES  # mode を明示した検索は、使えないとき語の一致へ切り替えない
    if not explicit:
        mode = "hybrid"
    mode_used = mode
    es_hits, degrade_reason = [], None
    # `exact`（識別子の完全一致）。`query` が無ければ完全一致だけで引き（本文検索を使わない）、あれば完全一致で絞ってから本文で順位付けする
    exact = search.normalize_exact(args.get("exact"))
    exact_kw = {"exact": exact} if exact else {}
    if exact and not q.strip():
        mode_used = "keyword"
        es_hits, degrade_reason = search.search_exact(world, exact, scope_paths=sp_es, k=used_max_hits,
                                                        layer=layer, k_ceiling=base.MAX_HITS_ABS_MAX)
    elif mode == "vector":
        es_hits, degrade_reason = search.search_knn_only(world, q, scope_paths=sp_es, k=used_max_hits,
                                                           layer=layer, k_ceiling=base.MAX_HITS_ABS_MAX, **exact_kw)
    elif mode == "keyword":
        es_hits, degrade_reason = search.search(world, q, scope_paths=sp_es, k=used_max_hits, layer=layer,
                                                  vector=False, k_ceiling=base.MAX_HITS_ABS_MAX, **exact_kw)
    else:
        es_hits, degrade_reason = search.search(world, q, scope_paths=sp_es,
                                                  k=used_max_hits, layer=layer,
                                                  k_ceiling=base.MAX_HITS_ABS_MAX, allow_keyword=not explicit, **exact_kw)
        if not explicit and degrade_reason == "es_query_failed" and es_hits:
            mode_used = "keyword"
        if degrade_reason in _ES_VECTOR_FALLBACK_REASONS:
            mode_used = "keyword"
            if explicit:
                es_hits, mode_used = [], mode
    return es_hits, degrade_reason, mode_used


def _es_valid_hits(world: str, es_hits: list, deadline: float | None, excluded: dict) -> tuple[list, list]:
    """ES のヒットから、今の資料フォルダに実在し秘匿でないものだけを残す。`(残したヒット, 除外前の順位)` を返し、除いた件数を `excluded` に足す。"""
    from .... import documents
    valid = documents.existing_rels(world, [h.get("doc_id") for h in es_hits], deadline=deadline)
    unreadable = _unreadable_rels(world, {h.get("doc_id") for h in es_hits} - valid, deadline)
    # 秘匿名文書（秘匿判定の導入前に索引化されたヒット）はここで一律に弾き、件数（`count`／`docs`）にも含めない（`_safe_doc_path` の秘匿ガードは es_search を通らないため）
    valid_es_hits = []
    hit_ranks = []  # valid_es_hits と同じ並びの、除外前の並びでの順位
    for rank0, h in enumerate(es_hits, 1):
        did = h.get("doc_id")
        if not did or did not in valid:
            excluded["unreadable" if did in unreadable else "not_current"] += 1
            continue
        if text_kind.is_sensitive_doc_id(did):
            base._log.warning("es_search: 秘匿名のため対象外にしました（ext=%s）", Path(did).suffix.lower())
            excluded["withheld"] += 1
            continue
        valid_es_hits.append(h)
        hit_ranks.append(rank0)
    return valid_es_hits, hit_ranks


def _unreadable_rels(world: str, rels, deadline: float | None) -> set:
    """実在を確かめられなかった rel のうち、無いのではなく原本を読めない（権限・入出力の失敗）もの。"""
    from .... import documents
    out = set()
    for rel in rels:
        if not isinstance(rel, str) or documents.valid_rel_parts(rel) is None:
            continue
        try:
            documents.existing_rels(world, [rel], deadline=deadline, strict=True)
        except OSError:
            out.add(rel)
    return out


def _es_hit_dicts(valid_es_hits: list) -> list:
    """残した ES のヒットを、grep のヒットと同じ形の dict にする。"""
    return [{"doc_id": h["doc_id"], "line": h.get("line"), "text": h.get("text", ""),
             "span": [h.get("line"), h.get("line")], "ext": h.get("ext"),
             "score": h.get("score"),  # 親返しの並び順にのみ使う・LLM 出力へは出さない
             **({"keyword_match": h["keyword_match"]} if h.get("keyword_match") is not None else {}),
             **({"matched_fields": h["matched_fields"]} if h.get("matched_fields") else {}),
             **({"highlight_fragment": True} if h.get("highlight_fragment") else {}),
             **({"locator": h["locator"]} if h.get("locator") is not None else {}),
             **({"chunk_id": h["chunk_id"]} if h.get("chunk_id") is not None else {}),
             **({"parent_id": h["parent_id"]} if h.get("parent_id") is not None else {}),
             **({"row_group_chunk_ids": h["row_group_chunk_ids"]} if h.get("row_group_chunk_ids") else {}),
             **({"row_group_exact_chunk_ids": h["row_group_exact_chunk_ids"]} if h.get("row_group_exact_chunk_ids") else {})}
            for h in valid_es_hits]


def _es_fetch(args: dict, world: str, sp, layer, deadline: float | None, max_hits: int | None,
              q: str) -> _Fetched | dict:
    """es_search の問い合わせと実在の確かめ。範囲の指定が誤りなら、そのまま返す結果の dict を返す。"""
    # 全文検索（ES hybrid）は offset ページングを持たない（kNN の候補集合がページを跨いで固定できず、順位の入れ替わりで重複と欠落が起きる）。上限 `max_hits` は管理画面の調べる深さが決める内部の値で、AI が渡す引数ではない
    used_max_hits = max_hits or base.MAX_HITS
    mode = str(args.get("mode", "")).strip().lower()
    if "mode" in args and mode not in _ES_MODES:
        return {"hits": [], "error": "mode は hybrid、keyword、vector のどれかを指定してください。"}
    if mode in ("hybrid", "vector") and not q.strip() and search.normalize_exact(args.get("exact")):
        return {"hits": [], "error": "指定した検索方式には query が必要です。完全一致だけなら mode を省略してください。"}
    if not isinstance(args.get("rerank"), (bool, type(None))):
        return {"hits": [], "error": "rerank は true か false を指定してください。"}
    sp_es, prefix_error = base._narrow_scope_by_prefix(sp, args.get("path_prefix"))
    if prefix_error:
        return {"hits": [], "error": prefix_error}
    from .... import documents  # ES ヒットは現資料フォルダに実在する doc だけ採用
    # 古い ES 索引由来の 404／別内容リンクを引用／出典に出さない。実在の確認は返ったヒットの doc_id だけに行う（木は歩かない）
    documents.existing_rels(world, (), deadline=deadline)  # 期限切れなら ES に問い合わせず ScopeWalkDeadlineExceeded
    try:
        es_hits, degrade_reason, mode_used = _es_raw_hits(args, world, sp_es, layer, q, used_max_hits)
    except mcp_context.CheckEmbeddingBlocked as exc:
        return {"hits": [], "error": str(exc)}
    # 上限到達は実在チェック・秘匿名除外の前（生ヒット数）で判定する
    cap_reached = len(es_hits) >= used_max_hits
    excluded = {"not_current": 0, "unreadable": 0, "withheld": 0}
    valid_es_hits, hit_ranks = _es_valid_hits(world, es_hits, deadline, excluded)
    fetched = _Fetched(hits=_es_hit_dicts(valid_es_hits), hit_ranks=hit_ranks, used_max_hits=used_max_hits,
                       cap_reached=cap_reached, degrade_reason=degrade_reason, excluded=excluded,
                       mode_used=mode_used, es_hits=es_hits, valid_es_hits=valid_es_hits)
    if rerank_hits.requested(args):
        rerank_hits.apply(q, world, sp_es, layer, deadline, search.normalize_exact(args.get("exact")), fetched)
    return fetched


def _grep_fetch(args: dict, world: str, sp, layer, deadline: float | None, max_hits: int | None, q: str,
                truncated_docs: list, grep_stats: dict, partial_on_deadline: bool) -> _Fetched | dict:
    """ripgrep_search の 1 ページを探す。天井に達していて探せないなら、そのまま返す結果の dict を返す。"""
    try:
        offset = int(args.get("offset") or 0)
    except (TypeError, ValueError):
        offset = 0
    offset = max(0, offset)
    sp, prefix_error = base._narrow_scope_by_prefix(sp, args.get("path_prefix"))   # 絞り込みは利用者の範囲の内側だけ（広げない）
    if prefix_error:
        return {"hits": [], "error": prefix_error}
    # `offset` は LLM が渡す未検証値。絶対上限 `MAX_HITS_ABS_MAX` を「offset＋このページの件数」の合計に適用し、`offset` 自体は巻き戻さない。ページの件数 `used_max_hits` を縮めて天井を守り、`offset` が天井以上なら空を返す
    used_max_hits = min((max_hits or base.MAX_HITS), max(0, base.MAX_HITS_ABS_MAX - offset))
    if used_max_hits <= 0:
        # 絶対上限（`MAX_HITS_ABS_MAX`）に達していてこれ以上は取れない＝空は「該当なし」ではなく上限到達
        return {"hits": [], "truncated": True, "limit_reached": True,
                "max_hits_abs": base.MAX_HITS_ABS_MAX}
    # `truncated_docs`: `_GREP_FILE_CAP_BYTES` で打ち切られた文書の doc_id（ヒット 0 件の打切り文書も載る）
    hits = grep_tool.grep_search(q, world, max_hits=used_max_hits, scope_paths=sp,
                                 deadline=deadline, layer=layer, truncated_docs=truncated_docs,
                                 offset=offset, stats=grep_stats, ocr=True,
                                 **({"partial_on_deadline": True} if partial_on_deadline else {}))
    hit_ranks = list(range(offset + 1, offset + len(hits) + 1))  # 続きのページは元の検索の順位で数える
    pending = None
    from ....publication import sources
    if layer != "code" and (deadline is None or deadline - time.monotonic() > grep_ocr.pending_budget()) and sources.available(world):
        pending = grep_ocr.pending_count(world, path_rules.rules_for(world).extend_scope(sp), path_rules.rules_for(world))
    return _Fetched(hits=hits, hit_ranks=hit_ranks, used_max_hits=used_max_hits, offset=offset,
                    body_hits=sum(1 for h in hits if h.get("source") != "ocr"), ocr_pending=pending)


def _rag_item(h: dict, text_for_llm: str, hint) -> dict:
    """rag チャンク由来のヒットを、親返しへ渡す 1 件にする。"""
    rag_item = {
        "chunk_id": h["chunk_id"], "parent_id": h.get("parent_id"),
        "locator": h.get("locator"), "score": h.get("score"), "text": text_for_llm,
    }
    if h.get("keyword_match") is not None:
        rag_item["keyword_match"] = h["keyword_match"]
    if h.get("matched_fields"):
        rag_item["matched_fields"] = h["matched_fields"]
    if h.get("row_group_chunk_ids"):
        rag_item["row_group_chunk_ids"] = h["row_group_chunk_ids"]
        rag_item["hint"] = hint
    if h.get("row_group_exact_chunk_ids"):  # exact で当たった束の行（束の中のどの行の識別子で当たったか）
        rag_item["row_group_exact_chunk_ids"] = h["row_group_exact_chunk_ids"]
    return rag_item


def _legacy_hit_view(name: str, h: dict, text_for_llm: str, redacted_text: str) -> dict:
    """親返しをしないヒットを、AI へ返す 1 件の形にする（本文の切り詰めの前）。"""
    hit_view = {"doc_id": h["doc_id"], "line": h["line"], "text": text_for_llm}
    if h.get("keyword_match") is not None:
        hit_view["keyword_match"] = h["keyword_match"]
    if h.get("matched_fields"):
        hit_view["matched_fields"] = h["matched_fields"]
    if h.get("file_truncated"):
        # `file_truncated`（`_GREP_FILE_CAP_BYTES` で打ち切られたファイル由来のヒット）を転送する（読む経路と同じ語彙で、cap より後ろが検索できていない可能性を黙らせない）
        hit_view["file_truncated"] = True
    if h.get("char") is not None and redacted_text == h["text"] and not h.get("section_truncated"):
        hit_view["char"] = h["char"]  # 一致行の中の文字位置（0 始まり）。read_doc の start_char へ渡せる。伏せ字で本文が変わったヒットと、本文が上限で切れたヒット（切れた側の秘密で read_doc の伏せ字化後の位置とずれる）には付けない
    if h.get("encoding_caution"):
        # 一部が化けているヒットの注意文（`encoding_caution`）も転送する
        hit_view["encoding_caution"] = h["encoding_caution"]
    if h.get("highlight_fragment"):
        hit_view["highlight_fragment"] = True  # 出力の前に外す（行の目安を付けない判定にだけ使う）
    if h.get("section_truncated"):
        hit_view["section_truncated"] = True  # 節・窓の本文が 64KiB の上限で切れている（全文は read_doc／read_around）
    if h.get("source") == "ocr":  # 画像の中の文字（OCR の平文）の当たり
        hit_view["source"] = "ocr"
        hit_view["ocr"] = h.get("ocr") or {}
    if name == "es_search":
        hit_view["fragment"] = True  # ES のヒット本文は文書の断片
    return hit_view


def _hit_template(name: str, hits: list, hit_ranks: list, q_hit: str, docs: set, cites: list) -> _HitTemplate:
    """ヒットごとに出典・引用を足し、出力の順の枠と親返しへ渡す束を組む。"""
    # 親返し（es_search 限定）: rag チャンク由来のヒット（`chunk_id` あり）は doc_id ごとに束ねて `_resolve_parent_return` へ渡し、legacy ヒット（40 行チャンク由来）は素通しする。
    # ① 引用（cites）・doc 収集・rag_groups の組み立て（1 回だけ）
    # ヒットはスコア降順のまま渡ってくる。`template`（出力順のプレースホルダ列）で各 doc の最初に出現したヒットの位置を予約し、legacy ヒットはその場で確定させる（検索結果全体のスコア降順を保つ）。
    # legacy ヒットの `text` はここではクリップしない（② が per_hit ごとに再構築するため、redaction・引用・rag_groups は 1 回で済ませる）
    parent_return_on = name == "es_search"
    t = _HitTemplate(template=[], rag_groups={}, rag_slot_index={}, template_scores=[], template_ranks=[],
                     template_span_start=[])
    for h, hit_rank in zip(hits, hit_ranks):
        docs.add(h["doc_id"])
        redact_hit = base._redact_keep_lines if name == "ripgrep_search" else base._redact
        redacted_text = redact_hit(h["text"])
        quote = redacted_text[:500]  # citation の quote（出典カードの表示用）だけ固定上限・LLM 向け本文は切らない
        if name == "ripgrep_search" and q_hit and q_hit.lower() not in quote.lower() and q_hit.lower() in redacted_text.lower():
            # 先頭 500 文字に一致行が無い節は、見出し行＋一致行の前後を抜粋にする
            quote = grep_tool.clip_hit_text(redacted_text, q_hit, h.get("line"), _QUOTE_MAX_BYTES,
                                            span_start=(h.get("span") or [None])[0])[:500]
        # rag_chunks 由来（locator あり）は位置ヒントを LLM への text にだけ添える（citation の quote は hint 抜き）。hint は本文と結合してから redaction を通す
        hint = citations.locator_hint(h.get("locator"))
        text_for_llm = redact_hit(f"{h['text']}（位置: {hint}）") if hint else redacted_text
        # 引用（cites）は tier に関わらず子チャンク単位のまま（親返しで粒度を落とさない）
        cites.append(citations.from_grep_hit(h, quote=quote, include_match=False))  # match 無し・整形は citations に集約
        if parent_return_on and h.get("chunk_id"):
            t.rag_groups.setdefault(h["doc_id"], []).append(_rag_item(h, text_for_llm, hint))
            if h["doc_id"] not in t.rag_slot_index:
                # 最初に出現した位置＝その doc の最高スコア。2 件目以降は予約済みの枠へ集約するだけ
                t.rag_slot_index[h["doc_id"]] = len(t.template)
                t.template.append(("rag", h["doc_id"]))
                t.template_scores.append(h.get("score"))
                t.template_ranks.append(hit_rank)
                t.template_span_start.append(None)
            continue
        t.template.append(("legacy", _legacy_hit_view(name, h, text_for_llm, redacted_text)))
        t.template_scores.append(h.get("score"))
        t.template_ranks.append(hit_rank)
        t.template_span_start.append((h.get("span") or [None])[0])
    return t


def _hit_views(name: str, per_hit: int, world: str, sp, layer, tr_max_bytes: int, q_hit: str,
               t: _HitTemplate) -> tuple[list, bool]:
    """枠の各ヒットの本文を `per_hit` バイトに切り、親返しの束を残りの予算で解いて並べる。`(並べたヒット, 切ったか)` を返す。"""
    out = []
    any_clipped = False
    legacy_bytes = 0
    for (kind, payload), span_start in zip(t.template, t.template_span_start):
        if kind == "rag":
            out.append(None)  # 集約結果が確定するまでの予約枠
            continue
        hv = dict(payload)  # per_hit ごとに作り直す（元の template は不変に保つ）
        is_fragment = bool(hv.pop("highlight_fragment", False))
        if name == "ripgrep_search":
            # 一致行を落とさない: 見出し行＋一致行の前後を残し、離れた箇所は省略の印でつなぐ
            clipped_text = grep_tool.clip_hit_text(hv["text"], q_hit, hv.get("line"), per_hit, span_start=span_start)
            match_pos = None
        else:
            clipped_text, match_pos = base._clip_es_hit_text(hv["text"], q_hit, hv.get("line"), per_hit)
        if clipped_text != hv["text"]:
            hv["text"] = clipped_text
            hv["text_truncated"] = True
            if match_pos is not None and isinstance(hv.get("line"), int) and not is_fragment:
                hv["match_line"] = match_pos[0]  # read_doc の start_line に渡す目安（旧方式のチャンクは先頭の空行が落ちて数行ずれ得る）。文字位置は返さない
            any_clipped = True
        legacy_bytes += len(hv["text"].encode("utf-8"))
        out.append(hv)
    if t.rag_groups:
        # legacy ヒット分（クリップ後の実バイト数）を先に差し引いた残りが rag doc 群の予算
        budget_for_rag = max(0, tr_max_bytes - legacy_bytes)
        resolved = parent_return._resolve_parent_return(world, t.rag_groups, sp, layer, budget_for_rag, t.parent_cache)
        resolved_by_doc = {r["doc_id"]: r for r in resolved}
        for doc_id, idx in t.rag_slot_index.items():
            out[idx] = resolved_by_doc[doc_id]  # 予約した代表位置へ集約結果を差し戻す（順位保持）
            if resolved_by_doc[doc_id].get("text_truncated"):
                any_clipped = True  # 親返し側（1 文書あたりの上限）で切られた doc も最上位の切り詰めフラグへ合流させる
    return out, any_clipped


def _matched_docs(hits: list, max_bytes: int) -> dict:
    """この呼び出しで当たった資料と、資料ごとの当たり（ヒット）の数（当たりの順・本文を削っても残す一覧）。
    一覧は `max_bytes` の 4 分の 1 までで、載せきれない資料の数は `matched_docs_omitted`。"""
    counts: dict = {}
    for h in hits:
        counts[h["doc_id"]] = counts.get(h["doc_id"], 0) + 1
    rows = [{"doc_id": d, "hit_count": n} for d, n in counts.items()]
    kept, used = [], 0
    for row in rows:
        used += len(json.dumps(row, ensure_ascii=False).encode("utf-8")) + 2
        if used > max_bytes // 4:
            break
        kept.append(row)
    return {"matched_docs": kept, **({"matched_docs_omitted": len(rows) - len(kept)} if len(kept) < len(rows) else {})}


def _view_marks(name: str, out: list, any_clipped: bool, layer, fetched: _Fetched, truncated_docs: list,
                grep_stats: dict, tr_max_bytes: int) -> dict:
    """並べたヒットに、打ち切り・方式・縮退・除外・切り詰めの印を付けた結果を組む。ripgrep_search は先頭に当たった資料の一覧を置く。"""
    view = {**_matched_docs(fetched.hits, tr_max_bytes), "hits": out} if name == "ripgrep_search" else {"hits": out}
    # ヒット上限（used_max_hits）に達した検索は母集団の一部しか返していないため打ち切りの印を返す。`next_offset` は ripgrep_search だけが持ち、`MAX_HITS_ABS_MAX` 未満のときだけ付ける（ちょうど天井に達するページは「ここで終わり」の合図として省く）
    body_hits = fetched.body_hits if name == "ripgrep_search" else len(fetched.hits)
    if fetched.cap_reached or body_hits >= fetched.used_max_hits:
        view["truncated"] = True
        if name == "ripgrep_search" and fetched.offset + fetched.used_max_hits < base.MAX_HITS_ABS_MAX:
            view["next_offset"] = fetched.offset + fetched.used_max_hits
        if name == "es_search":  # 上限は断片の数（同じ資料の断片で枠が埋まると、返した資料の数は取得した断片の数より少ない）
            view.update(fetched_chunks=len(fetched.es_hits), returned_docs=len({h["doc_id"] for h in fetched.valid_es_hits}), fetch_cap=fetched.used_max_hits)
    if name == "es_search":
        view["mode_used"] = fetched.mode_used
        view.update({"rerank": fetched.rerank} if fetched.rerank else {})
        if layer != "docs":  # 層が code を含む。ソースは ES に入っていないので、探し方を案内する（エラーにはしない）
            view["notice"] = _ES_NO_SOURCE_NOTICE
    if fetched.degrade_reason:  # es_search のみ・BM25 継続時の縮退理由
        view["degrade_reason"] = fetched.degrade_reason
    if truncated_docs:  # ripgrep_search のみ・打切りで探せていない文書
        view["truncated_docs"] = truncated_docs[:_TRUNCATED_DOCS_MAX]
        if len(truncated_docs) > _TRUNCATED_DOCS_MAX:
            view["truncated_docs_total"] = len(truncated_docs)  # 一覧は先頭だけ・総数
    if grep_stats.get("deadline_exceeded"):  # ripgrep_search のみ・期限までに見つかった分だけ（続きの offset は付けない）
        view["deadline_exceeded"] = True
        view["truncated"] = True
        view.pop("next_offset", None)
        view["notice"] = base.DEADLINE_PARTIAL_NOTICE
    for _k in ("unreadable_files", "unreadable_dirs", "ocr_more_hits", "ocr_partial"):  # ripgrep_search のみ・探せていない数・OCR の枠を超えた当たりの数・期限で OCR を途中まで
        view.update({_k: grep_stats[_k]} if grep_stats.get(_k) else {})
    if fetched.ocr_pending:  # ripgrep_search のみ・範囲の中で OCR が済んでいない画像を持つ文書の数（当たりなしとは区別する）
        view["ocr_pending_docs"] = fetched.ocr_pending
    excluded = fetched.excluded
    if any(excluded.values()):  # es_search のみ・結果から除いたヒット
        view["excluded_hits"] = {k: v for k, v in excluded.items() if v}
    if any(isinstance(v, dict) and v.get("section_truncated") for v in out):
        view["section_truncated"] = True
    if any_clipped:
        # ヒット単位のクリップを最上位にも申告する（`tool_result_clipped` 計測は最上位キーしか見ない）
        view["text_truncated"] = True
    return view


def _build_view(name: str, per_hit: int, world: str, sp, layer, tr_max_bytes: int, q_hit: str, fetched: _Fetched,
                t: _HitTemplate, truncated_docs: list, grep_stats: dict) -> dict:
    """`per_hit` バイトの割り当てで `view` を組む。"""
    out, any_clipped = _hit_views(name, per_hit, world, sp, layer, tr_max_bytes, q_hit, t)
    return _view_marks(name, out, any_clipped, layer, fetched, truncated_docs, grep_stats, tr_max_bytes)


def _run_search(name: str, args: dict, world: str, sp, layer, deadline: float | None, max_hits: int | None,
                tr_max_bytes: int, partial_on_deadline: bool) -> tuple[dict, set, list, list]:
    """`ripgrep_search`・`es_search` を実行し、`run_tool` と同じ 4 つ組を返す。"""
    docs: set = set()
    cites: list = []
    cards: list = []
    q = str(args.get("query") or "")
    q_hit = q.strip()  # grep 本体と同じく前後の空白を除いた語で一致行を探す
    truncated_docs: list = []  # ripgrep_search のみ（es_search は空のまま）
    grep_stats: dict = {}  # ripgrep_search のみ（読めずに飛ばしたファイルの件数）
    if name == "es_search":
        fetched = _es_fetch(args, world, sp, layer, deadline, max_hits, q)
    else:
        fetched = _grep_fetch(args, world, sp, layer, deadline, max_hits, q, truncated_docs, grep_stats,
                              partial_on_deadline)
    if isinstance(fetched, dict):
        return (fetched, docs, cites, cards)
    t = _hit_template(name, fetched.hits, fetched.hit_ranks, q_hit, docs, cites)
    # ② per_hit を割り当てて `view` を組み立て、直列化後の実バイト数で収まりを保証する
    per_hit = max(base._HIT_TEXT_MIN_BYTES, tr_max_bytes // max(1, len(fetched.hits)))  # 実際に返すヒット数で割る
    view = _build_view(name, per_hit, world, sp, layer, tr_max_bytes, q_hit, fetched, t, truncated_docs, grep_stats)
    # `per_hit` は text だけの割当てで、付帯情報と JSON 構造分を数えていない。直列化後の実バイト数が `tr_max_bytes` を超えたら、`per_hit` を詰めて再構築する（最大 4 回・下限 `_HIT_TEXT_MIN_BYTES`）。
    # 超過のまま外側の `mcp_result_clip._clip_tool_result` に任せると `next_offset` 等の構造が失われるため。それでも収まらない極端なケースだけ外側のクリップ（fail-open）に委ねる
    attempts = 1
    while (per_hit > base._HIT_TEXT_MIN_BYTES
          and len(json.dumps(view, ensure_ascii=False).encode("utf-8")) > tr_max_bytes
          and attempts < 4):
        per_hit = max(base._HIT_TEXT_MIN_BYTES, int(per_hit * 0.75))
        view = _build_view(name, per_hit, world, sp, layer, tr_max_bytes, q_hit, fetched, t, truncated_docs,
                           grep_stats)
        attempts += 1
    if name == "es_search":
        hit_state._set_hit_scores(t.template_scores)
    hit_state._set_hit_ranks(t.template_ranks)
    from ....publication import sources
    if name == "ripgrep_search" and layer != "code":
        excluded = sources.excluded(world)
        if excluded is None:
            view["notice"] = (view.get("notice", "") + " 変換済み本文・展開済み資料・OCRは検索の対象外です。資料一覧から選び、原本を直接確認してください。").strip()
        elif excluded:
            view["notice"] = (view.get("notice", "") + " 変更・未確認の原本に対応する変換済み本文と、展開済み資料・OCRは検索の対象外です。").strip()
    elif name == "es_search" and fetched.degrade_reason == "es_unavailable" and sources.excluded(world) is None:
        view["source_unavailable"] = True
        view["notice"] = sources.unavailable_reason(world) + " 原本は一覧と直接読み取りで確認してください。"
    return (view, docs, cites, cards)
