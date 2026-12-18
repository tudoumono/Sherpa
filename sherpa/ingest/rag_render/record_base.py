"""record の骨組み（本文・出典・並び順）を作る。"""
from __future__ import annotations

from .. import evidence_ir; from ..doc_context import core
from . import base


def _observation_line_numbers(pieces: list[dict]) -> list[int]:
    """本文（`exact_text`）の中で、描画が付けた状態・重なり・関係の行（観測の行）の 0 始まりの行番号。利用者の通常の値の行と区別するための出自。"""
    numbers: list[int] = []
    offset = 0
    for piece in pieces:
        total = piece["exact"].count("\n") + 1
        count = piece.get("observation_line_count") or 0
        numbers.extend(range(offset + total - count, offset + total))
        offset += total
    return numbers


def _record_evidence_ids(pieces: list[dict]) -> list[str]:
    """片の要素 ID と束ねた相手の出典の要素 ID を、初出の順で重ねずに並べる。"""
    return list(dict.fromkeys(
        evidence_id
        for piece in pieces
        for evidence_id in (
            piece.get("evidence_id"),
            *(citation["evidence_id"] for citation in piece.get("extra_citations", [])),
        )
        if isinstance(evidence_id, str) and evidence_id
    ))


def _record_citations(pieces: list[dict]) -> list[dict]:
    """片ごとの出典と束ねた相手の出典を、同じ中身を 1 つにして初出の順で並べる。"""
    citations = []
    for piece in pieces:
        citations.append(_citation(piece))
        citations.extend(piece.get("extra_citations", []))
    return list({
        base._SORTED_JSON(citation): citation
        for citation in citations
    }.values())


def _record_identifier_summary(pieces: list[dict]) -> tuple[list[dict], int, int, bool, dict[str, list[str]]]:
    """片の識別子の言及を集計する。戻り値は (上限までの言及, 溢れた数, 言及の数, 欠けが無いか, 役割ごとの値)。"""
    all_identifier_mentions = list({
        base._COMPACT_JSON(mention): mention
        for piece in pieces
        for mention in piece.get("identifier_mentions", [])
        if isinstance(mention, dict)
    }.values())
    piece_overflow_count = sum(
        count if isinstance((count := piece.get("identifier_mention_overflow_count")), int) and not isinstance(count, bool)
        else 0
        for piece in pieces
    )
    aggregate_overflow_count = max(
        0, len(all_identifier_mentions) - core.IDENTIFIER_MAX_MENTIONS_PER_CHUNK,
    )
    identifier_mentions = all_identifier_mentions[:core.IDENTIFIER_MAX_MENTIONS_PER_CHUNK]
    overflow_count = piece_overflow_count + aggregate_overflow_count
    mention_count = len(identifier_mentions) + overflow_count
    metadata_complete = (
        overflow_count == 0
        and all(piece.get("identifier_metadata_complete", True) is True for piece in pieces)
    )
    exact_identifier_values = {
        role: list(dict.fromkeys(
            mention["value"]
            for mention in identifier_mentions
            if mention.get("role") == role and isinstance(mention.get("value"), str)
        ))
        for role in ("record_identity", "reference", "unclassified")
    }
    return identifier_mentions, overflow_count, mention_count, metadata_complete, exact_identifier_values


def _base_record(
    *,
    source_hash: str,
    kind: str,
    logical_record_id: str,
    group_index: int,
    group_count: int,
    section_path: list[str],
    pieces: list[dict],
    sort_key: tuple,
    context_prefix: str = "",
    parent_id: str | None = None,
    source_name: str | None = None,
    document_context: dict | None = None,
    region_context: dict | None = None,
    record_keys: list[dict] | None = None,
    related_record_ids: list[str] | None = None,
    context_confidence: float | None = None,
) -> dict:
    evidence_ids = _record_evidence_ids(pieces)
    citations = _record_citations(pieces)
    facts = "\n".join(piece["semantic"] for piece in pieces)
    semantic = "\n".join(part for part in (context_prefix, facts) if part)
    markdown = "\n\n".join(part for part in (context_prefix, "\n\n".join(
        piece["markdown"] for piece in pieces)) if part)
    exact = "\n".join(piece["exact"] for piece in pieces)
    observation_lines = _observation_line_numbers(pieces)
    record_id = base._stable_id(
        "rag-record", source_hash, kind, logical_record_id, group_index, group_count,
        evidence_ids, [piece["text_span"] for piece in pieces], semantic,
    )
    identifier_mentions, overflow_count, mention_count, metadata_complete, exact_identifier_values = (
        _record_identifier_summary(pieces))
    return {
        "record_id": record_id,
        "logical_record_id": logical_record_id,
        "kind": kind,
        "field_group_index": group_index,
        "field_group_count": group_count,
        "section_path": section_path,
        "semantic_text": semantic,
        "markdown_text": markdown,
        "exact_text": exact,
        "observation_lines": observation_lines,
        "evidence_ids": evidence_ids,
        "citations": citations,
        "relations": list({
            base._SORTED_JSON(relation): relation
            for piece in pieces for relation in piece.get("relations", [])
        }.values()),
        "_sort_key": sort_key,
        "parent_id": parent_id,
        "source_name": source_name,
        "document_context": document_context or {},
        "region_context": region_context or {},
        "record_keys": record_keys or [],
        "identifier_mentions": identifier_mentions,
        "identifier_metadata_complete": metadata_complete,
        "identifier_mention_count": mention_count,
        "identifier_mention_overflow_count": overflow_count,
        "identifier_mention_limit": core.IDENTIFIER_MAX_MENTIONS_PER_CHUNK,
        "record_identity_values_exact": exact_identifier_values["record_identity"],
        "reference_values_exact": exact_identifier_values["reference"],
        "unclassified_identifier_values_exact": exact_identifier_values["unclassified"],
        "related_record_ids": related_record_ids or [],
        "context_confidence": context_confidence,
    }


def _citation(piece: dict) -> dict:
    citation = {"locator": piece["locator"]}
    if isinstance(piece.get("evidence_id"), str) and piece["evidence_id"]:
        citation["evidence_id"] = piece["evidence_id"]
    for key in ("coverage_id", "coverage_status", "content_basis", "reason_code"):
        if piece.get(key) is not None:
            citation[key] = piece[key]
    # 単純な一段見出しはbodyに同じfield名がある。結合見出しの階層だけcitationにも残す。
    header_path = piece.get("header_path", [])
    if len(header_path) > 1:
        citation["header_path"] = header_path
    if piece.get("text_span") is not None:
        citation["text_span"] = piece["text_span"]
    if piece.get("evidence_state"):
        citation["evidence_state"] = piece["evidence_state"]
    if piece.get("object_metadata"):
        citation["object_metadata"] = piece["object_metadata"]
    return citation


def _alias_citation(element: evidence_ir.EvidenceElement) -> dict:
    return {
        "evidence_id": element.element_id,
        "locator": base._compact_locator(element.locator),
        "evidence_state": {"visibility": element.visibility, "lifecycle": element.lifecycle},
    }


def _record_sort_key(
    locator: evidence_ir.Locator,
    order: int,
    row: int = 0,
    index: int = 0,
) -> tuple:
    """PPTXはXML/z順ではなく、slide内の上→下・左→右を優先して並べる。"""
    if locator.slide is not None:
        bbox = locator.bbox or [0, 0, 0, 0]
        paint_order = locator.extension.get("paint_order", order)
        return (f"slide:{locator.slide:08d}", float(bbox[1]), float(bbox[0]), paint_order, row, index)
    if locator.page is not None:
        bbox = locator.bbox or [0, 0, 0, 0]
        return (f"page:{locator.page:08d}", -float(bbox[3]), float(bbox[0]), order, row, index)
    return (" / ".join(base._section(locator)), order, 0, 0, row, index)
