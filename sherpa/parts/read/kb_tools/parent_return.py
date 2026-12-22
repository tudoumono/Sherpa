"""es_search のヒットの親返し（rag.md の領域とチャンクの層の本文）。"""
from __future__ import annotations

from ....es import rag_chunks, search
from . import base, doc_paths


# 親返し: es_search のヒットを doc_id で束ね、予算内なら rag.md の領域（P2）を返す（常時 ON）。
# P2 の対象チャンク集合を ES から引く 1 クエリあたりの取得上限（`es.search.chunk_ids_for_parent` の `limit`）。env 化しない
_PARENT_RETURN_REGION_CHUNKS_MAX = 5000

def _scan_rag_md_chunks(world: str, doc_id: str, sp, layer, target_chunk_ids, byte_cap: int | None) -> dict | None:
    """rag.md をアンカー（`<!-- chunk:{chunk_id} -->`）単位でストリーミング走査し、`target_chunk_ids` に属するチャンクの本文だけを集める（1 回の走査）。
    対象外のチャンク本文は保持せず、全件そろうか `byte_cap`（None は無制限）超過か読込の上限で打ち切る。
    戻り値: `{"collected": {chunk_id: 本文}, "order": 見つけた順の chunk_id, "over": byte_cap 超過で打ち切った, "reader_cut": 読込の上限で打ち切った}`。対象が空・開けないときは None。
    """
    if not target_chunk_ids:
        return None
    f, err = doc_paths._open_doc_stream(world, doc_id, sp, layer)
    if err is not None:
        return None
    remaining = set(target_chunk_ids)
    collected: dict = {}
    order: list = []
    cur_id = None
    cur_buf: list = []
    total_bytes = 0
    over = False
    reader = None

    def _close(cid: str, buf: list) -> None:
        nonlocal total_bytes, over
        body = "\n".join(buf).strip()
        collected[cid] = body
        order.append(cid)
        remaining.discard(cid)
        total_bytes += len(body.encode("utf-8"))
        if byte_cap is not None and total_bytes > byte_cap:
            over = True

    try:
        reader, it, _enc_caution = doc_paths._stream_doc_lines(f)  # 親返しの抜粋には注意文を付けない
        for line in it:
            anchor_id = rag_chunks.rag_md_anchor_chunk_id(line)
            if anchor_id is not None:
                if cur_id is not None and cur_id in remaining:
                    _close(cur_id, cur_buf)
                    if over:
                        break
                if not remaining:
                    break
                cur_id, cur_buf = anchor_id, []
                continue
            if cur_id is not None and cur_id in remaining:
                cur_buf.append(line)
        else:
            # EOF（break していない）＝最後のアンカーの本文が未確定なら確定させる。読込の上限で途切れたときは途中までの本文なので確定させない
            if cur_id is not None and cur_id in remaining and not (reader.truncated or reader.line_overflowed):
                _close(cur_id, cur_buf)
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        f.close()
    return {"collected": collected, "order": order, "over": over,
            "reader_cut": bool(reader is not None and (reader.truncated or reader.line_overflowed))}


def _region_text_from_scan(scan: dict, target_chunk_ids, byte_cap: int, info: dict | None = None) -> str | None:
    """`_scan_rag_md_chunks` の結果から、`target_chunk_ids` に属するチャンクの本文を見つけた順につないで返す（`byte_cap` 超過・1 件も無いときは None）。`info` の中身は `_rag_md_region_text` と同じ。"""
    ids = set(target_chunk_ids)
    order = [cid for cid in scan["order"] if cid in ids]
    missing = len(ids) - len(order)
    over = sum(len(scan["collected"][cid].encode("utf-8")) for cid in order) > byte_cap
    if info is not None:
        info.update(scanned=True, over=over, read_cut=bool(scan["reader_cut"] and missing), found_ids=set(order))
    if over or not order:
        return None
    if info is not None:
        info["missing_chunks"] = missing
    return "\n\n".join(scan["collected"][cid] for cid in order)


def _rag_md_region_text(world: str, doc_id: str, sp, layer, target_chunk_ids, byte_cap: int,
                        info: dict | None = None) -> str | None:
    """親返し P2: rag.md をアンカー（`<!-- chunk:{chunk_id} -->`）単位でストリーミング走査し、`target_chunk_ids` に属するチャンクの本文だけを集める。
    `info`（省略可）には、集められなかった対象チャンクの数を `info["missing_chunks"]`（本文を返せたときだけ）として返す（rag.md に無い・走査が cap で終わった等）。
    rag.md を開いて走査したときは `info["scanned"]`・`info["over"]`（`byte_cap` 超過で打ち切った）・`info["read_cut"]`（読込の上限で打ち切った＝`reader.truncated`／`line_overflowed`）・`info["found_ids"]`（見つけた chunk_id）も返す（`over`／`read_cut` のときの `found_ids` は途中までで、無かった証拠にならない）。
    `byte_cap` を超えたら None を返し、集めた部分的な本文は使わない（途中で打ち切ったものを完全なものとして返さない）。
    """
    scan = _scan_rag_md_chunks(world, doc_id, sp, layer, target_chunk_ids, byte_cap)
    if scan is None:
        return None
    return _region_text_from_scan(scan, target_chunk_ids, byte_cap, info)


_ROW_GROUP_CUT_READ_MORE = "束ねた行の完全な本文は予算に入らず省いた（text は検索用に短くした文字）。続きは read_doc／read_around で doc_id を読む"
_INGEST_TIME_NOTE = "（注: 取り込み時点の本文で、今の原本との対応は確かめていない）"


def _chunk_tier_texts(world: str, doc_id: str, sp, layer, items: list, scan_info: dict,
                      remaining: int, doc_ceiling: int) -> tuple:
    """親返しが tier="chunk" に縮退した doc の各ヒットの本文を決める。
    ① 行の束（`row_group_chunk_ids` あり）のヒットは、検索用に切った文字（vector_text）の代わりに rag.md から束の構成の完全な本文を読んで返す。予算（共有の残り・1 文書の上限）に入らなければ切った文字のまま省いた印を返す。
    ② rag.md を走査して chunk_id が見つからなかったヒットは ES の本文のまま返し、取り込み時点の内容である注記を付ける（rag.md を開けなかったとき、読込の上限で打ち切られて「無い」と言えないときは比べる相手が無いので付けない）。
    `scan_info`: 領域の読取（`_rag_md_region_text`）が返した `info`。戻り値: `(各ヒットの本文, 残り予算, 省いた束の chunk_id, 取り込み時点の chunk_id, 打ち切りで有無を確かめられなかった chunk_id)`。
    """
    texts = [it["text"] for it in items]
    cut: list = []
    ingest: list = []
    unread: list = []
    note_bytes = len(_INGEST_TIME_NOTE.encode("utf-8"))
    scanned = bool(scan_info.get("scanned")) and not scan_info.get("over") and not scan_info.get("read_cut")  # 打ち切った走査は「無かった」の証拠にならない
    scan_cut = bool(scan_info.get("scanned")) and bool(scan_info.get("read_cut")) and not scan_info.get("over")
    found = scan_info.get("found_ids") or set()
    group_union = {c for it in items for c in (it.get("row_group_chunk_ids") or [])}
    group_scan = _scan_rag_md_chunks(world, doc_id, sp, layer, group_union, None)  # 束の本文は文書ごとに 1 回の走査で集め、ヒットごとに配る
    for i, it in enumerate(items):
        group_ids = it.get("row_group_chunk_ids")
        unverified = False
        if group_ids:
            item_bytes = len(texts[i].encode("utf-8"))
            doc_bytes = sum(len(t.encode("utf-8")) for t in texts)
            cap = max(0, min(item_bytes + remaining, doc_ceiling - (doc_bytes - item_bytes)))
            info: dict = {}
            body = _region_text_from_scan(group_scan, group_ids, cap, info) if group_scan is not None else None
            if info.get("over"):
                cut.append(it["chunk_id"])
                continue
            if not info.get("scanned"):
                continue
            if body is None or info.get("missing_chunks"):
                if info.get("read_cut"):
                    unread.append(it["chunk_id"])  # 読込の上限で打ち切られた＝無いとは言えない
                    continue
                unverified = True
            else:
                hint = it.get("hint")
                full = base._redact(f"{body}（位置: {hint}）" if hint else body)
                delta = len(full.encode("utf-8")) - item_bytes
                if delta > remaining:
                    cut.append(it["chunk_id"])
                    continue
                texts[i] = full
                remaining -= delta
        elif scanned and it["chunk_id"] not in found:
            unverified = True
        elif scan_cut and it["chunk_id"] not in found:
            unread.append(it["chunk_id"])
        if unverified:
            ingest.append(it["chunk_id"])
            texts[i] += _INGEST_TIME_NOTE
            remaining = max(0, remaining - note_bytes)
    return texts, remaining, cut, ingest, unread


def _resolve_parent_return(world: str, rag_groups: dict, sp, layer, budget_for_rag: int,
                           parent_cache: dict | None = None) -> list:
    """親返し本体: doc_id ごとに束ねた rag チャンクのヒットを P2（領域）／chunk（子のみ）へ振り分ける。決定的な貪欲法:
    ① 全 doc の最低保証（子チャンク本文の合計＝`baseline`）を `budget_for_rag` から先に確保する（先頭の巨大文書が予算を食い尽くして子チャンクが消えるのを防ぐ）。
    ② 残り予算をベストスコア順（同点は doc_id 昇順）に使い、領域が「共有の残り予算」と「1 文書あたりの上限（`per_doc_cap`）」の両方に収まれば P2、収まらなければ chunk のままにする。`per_doc_cap` は総予算を doc 数で均等割り（下限 `_HIT_TEXT_MIN_BYTES`）した値。
    ③ 各 doc は必ず 1 エントリを返し、`tier` を必ず申告する。`per_doc_cap` に阻まれて領域を取れなかった doc には `text_truncated: true` を立てる（read_doc で補える余地を示す）。
    `rag_groups`: `{doc_id: [{"chunk_id", "parent_id", "locator", "score", "text"}, ...]}`（`text` は redaction 済みの子チャンク本文。行の束のヒットは `row_group_chunk_ids`・`hint` も持ち、tier="chunk" のとき `_chunk_tier_texts` が束の完全な本文を読み直す）。`budget_for_rag`: この tool result のうち rag doc 群に残っている予算（呼び出し元が計算する）。
    """
    if parent_cache is None:
        parent_cache = {}
    groups = []
    for doc_id, items in rag_groups.items():
        baseline = sum(len(it["text"].encode("utf-8")) for it in items)
        best_score = max(float(it.get("score") or 0) for it in items)
        groups.append((doc_id, items, baseline, best_score))
    remaining = max(0, budget_for_rag - sum(g[2] for g in groups))
    groups.sort(key=lambda g: (-g[3], g[0]))
    per_doc_cap = max(base._HIT_TEXT_MIN_BYTES, budget_for_rag // max(1, len(groups)))

    out = []
    for doc_id, items, baseline, _best_score in groups:
        chunk_ids = [it["chunk_id"] for it in items]
        tier = "chunk"
        text = "\n\n".join(it["text"] for it in items)  # 最低保証（redaction／クリップ済み）
        text_truncated = False
        region_capped = False
        parent_unfetched = False
        region_info = {}
        per_doc_ceiling = max(per_doc_cap, baseline)  # baseline（最低保証）自体は削らない
        parent_ids = sorted({it["parent_id"] for it in items if it.get("parent_id")})
        if parent_ids:
            if doc_id not in parent_cache:
                parent_cache[doc_id] = search.chunk_ids_for_parent(
                    world, doc_id, parent_ids, limit=_PARENT_RETURN_REGION_CHUNKS_MAX)
            es_ids = parent_cache[doc_id] or []
            # ES の取得が上限ちょうどまで返ったら、領域のチャンクが上限で打ち切られている可能性がある
            region_capped = len(es_ids) >= _PARENT_RETURN_REGION_CHUNKS_MAX
            parent_unfetched = not es_ids  # 親の領域のチャンク一覧を取れなかった（ES 不達・失敗）＝ヒット自身だけでは領域とは言えない
            target_ids = set(es_ids)
            target_ids |= set(chunk_ids)  # ヒット自身のチャンクは必ず含める（ES 反映漏れの安全弁）
            shared_cap = baseline + remaining
            region_cap = min(shared_cap, per_doc_ceiling)
            region_info = {}
            region_text = _rag_md_region_text(world, doc_id, sp, layer, target_ids, region_cap, region_info)
            if region_text and region_text.strip():
                delta_region = len(region_text.encode("utf-8")) - baseline
                if delta_region <= remaining:
                    text = base._redact(region_text)
                    tier = "region"
                    remaining -= delta_region
                    if region_info.get("missing_chunks"):
                        text_truncated = True
            if tier != "region" and per_doc_ceiling < shared_cap:
                # 1 文書あたりの上限が共有予算より先に効いた＝この文書は上限で頭打ちにされた
                text_truncated = True
        cut_chunks: list = []
        ingest_chunks: list = []
        if tier == "chunk":
            texts, remaining, cut_chunks, ingest_chunks, unread_chunks = _chunk_tier_texts(
                world, doc_id, sp, layer, items, region_info, remaining, per_doc_ceiling)
            text = "\n\n".join(texts)
            if cut_chunks or unread_chunks:
                text_truncated = True
        entry = {"doc_id": doc_id, "tier": tier, "text": text,
                 "chunks": [{"chunk_id": it["chunk_id"],
                             **({"locator": it["locator"]} if it.get("locator") is not None else {})}
                            for it in items]}
        if text_truncated:
            entry["text_truncated"] = True
        if tier == "chunk":
            entry["fragment"] = True  # 子チャンクだけ＝文書の一部（全文は read_doc／read_around）
        if parent_ids and not region_info.get("scanned"):
            entry["parent_text_unavailable"] = True
            entry["text_truncated"] = True
        if parent_unfetched:
            entry["fragment"] = True
            entry["text_truncated"] = True
            entry["tier"] = "chunk"
            if parent_cache[doc_id] is None:
                entry["parent_lookup_failed"] = True
            entry["parent_chunks_unfetched"] = True  # 親の領域のチャンクを取得できなかった（本文はヒットのチャンクだけ）
        if cut_chunks:
            entry["row_group_text_cut"] = {"chunks": cut_chunks, "read_more": _ROW_GROUP_CUT_READ_MORE}
        if ingest_chunks:
            entry["ingest_time_text"] = {"chunks": ingest_chunks}  # ES の本文のまま（今の rag.md に chunk_id が無い）＝取り込み時点の内容
        if region_capped:
            entry["text_truncated"] = True
            entry["region_chunks_capped"] = True  # 領域のチャンク取得が ES の取得上限（5000）に当たった
        if tier == "region" and region_info.get("missing_chunks"):
            entry["region_missing_chunks"] = region_info["missing_chunks"]  # 領域の一部のチャンクが集まらなかった
        if any(it.get("keyword_match") is not None for it in items):
            entry["keyword_match"] = any(it.get("keyword_match") for it in items)  # 束ねた子チャンクのどれかに語が一致していれば True
        matched_fields = list(dict.fromkeys(f for it in items for f in (it.get("matched_fields") or [])))
        if matched_fields:
            entry["matched_fields"] = matched_fields  # 束ねた子チャンクで語が当たった欄（text／labels／region_context）
        exact_chunk_ids = list(dict.fromkeys(c for it in items for c in (it.get("row_group_exact_chunk_ids") or [])))
        if exact_chunk_ids:
            entry["row_group_exact_chunk_ids"] = exact_chunk_ids  # exact で一致した束の中の行の chunk_id
        out.append(entry)
    return out
