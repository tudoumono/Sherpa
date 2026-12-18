"""表以外の要素と PDF の位置つき文字を record にする。"""
from __future__ import annotations

from pathlib import Path

from .. import evidence_ir, pdf_chunking; from ..doc_context import model
from . import base, identifiers, notes, text_split, record_base, context_labels, element_piece


def _pdf_group_records(
    ir: evidence_ir.EvidenceIR,
    ctx: model.ContextIR,
    elements: dict[str, evidence_ir.EvidenceElement],
    aliases: dict[str, list[evidence_ir.EvidenceElement]],
    suppressed: set[str],
    cell_ids: set[str],
) -> tuple[list[dict], set[str]]:
    """PDF の位置付き文字（1 行＝1 要素）を、同じページの読み順で 300〜400 字ごとの record にまとめる。

    設計: docs/design/rag.md「チャンク化の考え方」。出典は行ごとの citation を読み順のまま残す。
    戻り値は (record, まとめた要素の ID)。まとめない要素（関係・付随情報を持つもの、1 行が長すぎるもの）は従来どおり 1 要素 1 record。
    """
    source_name = ctx.source_name
    pieces: dict[str, dict] = {}
    for element in ir.elements:
        if element.element_id in cell_ids or element.element_id in suppressed or not pdf_chunking.eligible(element):
            continue
        piece = element_piece._element_piece(
            element, elements, ir.relations, source_name, context_labels._element_section_path(ir, ctx, element),
            include_native_metadata=True,
        )
        if piece is not None and not (piece["metadata_tail"] or piece["markdown_tail"] or piece["relations"]):
            pieces[element.element_id] = piece
    page_boxes = {
        element.locator.page: [float(value) for value in element.locator.bbox]
        for element in ir.elements
        if element.type == "page" and element.locator.page is not None and element.locator.bbox
    }
    groups = pdf_chunking.plan(
        [element for element in ir.elements if element.element_id in pieces], page_boxes,
        max_span_chars=base.MAX_TEXT_SPAN_CHARS,
    )
    records: list[dict] = []
    merged_ids: set[str] = set()
    for group in groups:
        first = group.elements[0]
        member_pieces = [pieces[member.element_id] for member in group.elements]
        section_path = context_labels._element_section_path(ir, ctx, first)
        exact = "\n".join(group.texts)
        header = "出所: " + " / ".join([f"原本「{Path(source_name).name}」", *section_path])
        if group.heading:
            header += f"\n見出し: 「{group.heading}」"
        semantic = f"{header}\n配置文字: 「{exact}」"
        extra_citations: list[dict] = []
        for member, piece in zip(group.elements, member_pieces, strict=True):
            if member is not first:
                extra_citations.append(record_base._citation(piece))
            for alias in aliases.get(member.element_id, []):
                alias_piece = element_piece._element_piece(
                    alias, elements, [], source_name, context_labels._element_section_path(ir, ctx, alias),
                    include_native_metadata=True,
                )
                if alias_piece is not None:
                    extra_citations.append(record_base._citation(alias_piece))
        merged = {
            **member_pieces[0],
            "semantic": semantic,
            "markdown": semantic,
            "exact": exact,
            "extra_citations": extra_citations,
            "identifier_mentions": [m for piece in member_pieces for m in piece.get("identifier_mentions", [])],
            "identifier_metadata_complete": all(
                piece.get("identifier_metadata_complete", True) is True for piece in member_pieces),
            "identifier_mention_count": sum(piece.get("identifier_mention_count", 0) for piece in member_pieces),
            "identifier_mention_overflow_count": sum(
                piece.get("identifier_mention_overflow_count", 0) for piece in member_pieces),
        }
        merged_ids.update(member.element_id for member in group.elements)
        records.append(record_base._base_record(
            source_hash=ir.source.content_hash,
            kind=first.type,
            logical_record_id=base._stable_id("logical-element", ir.source.content_hash, first.element_id),
            group_index=1,
            group_count=1,
            section_path=section_path,
            pieces=[merged],
            sort_key=record_base._record_sort_key(first.locator, first.order, 0, 1),
            source_name=Path(source_name).name,
            document_context={
                "source_name": Path(source_name).name,
                "sheet": first.locator.sheet,
                "slide": first.locator.slide,
                "page": first.locator.page,
            },
        ))
    return records, merged_ids


def _non_table_records(
    ir: evidence_ir.EvidenceIR,
    ctx: model.ContextIR,
    aliases: dict[str, list[evidence_ir.EvidenceElement]],
    suppressed: set[str],
    relation_notes: dict[str, list[str]] | None = None,
) -> list[dict]:
    source_name = ctx.source_name
    elements = {element.element_id: element for element in ir.elements}
    relation_notes = relation_notes if relation_notes is not None else notes._relation_notes(ir, elements)
    cell_ids = {element.element_id for element in ir.elements if element.type == "cell"}
    records: list[dict] = []
    merged_ids: set[str] = set()
    if ir.source.file_type == "pdf":
        records, merged_ids = _pdf_group_records(ir, ctx, elements, aliases, suppressed, cell_ids)
    for element in sorted(ir.elements, key=lambda item: item.order):
        if (element.element_id in cell_ids or element.element_id in suppressed
                or element.element_id in merged_ids or element.type in base._CONTAINER_TYPES):
            continue
        section_path = context_labels._element_section_path(ir, ctx, element)
        raw_piece = element_piece._element_piece(
            element,
            elements,
            ir.relations,
            source_name,
            section_path,
            include_native_metadata=ir.source.file_type in {"xlsx", "docx", "pptx", "pdf"},
            relation_lines=relation_notes.get(element.element_id),
        )
        if raw_piece is None:
            continue
        extra_citations = _alias_citations(ir, ctx, elements, aliases.get(element.element_id, []), source_name)
        if extra_citations:
            raw_piece["extra_citations"] = extra_citations
        pieces = _split_element_pieces(raw_piece, element, source_name, section_path)
        logical_record_id = base._stable_id("logical-element", ir.source.content_hash, element.element_id)
        for index, piece in enumerate(pieces, start=1):
            records.append(record_base._base_record(
                source_hash=ir.source.content_hash,
                kind=element.type,
                logical_record_id=logical_record_id,
                group_index=index,
                group_count=len(pieces),
                section_path=section_path,
                pieces=[piece],
                sort_key=record_base._record_sort_key(element.locator, element.order, 0, index),
                source_name=Path(source_name).name,
                document_context={
                    "source_name": Path(source_name).name,
                    "sheet": element.locator.sheet,
                    "slide": element.locator.slide,
                    "page": element.locator.page,
                },
            ))
    return records


def _alias_citations(
    ir: evidence_ir.EvidenceIR,
    ctx: model.ContextIR,
    elements: dict[str, evidence_ir.EvidenceElement],
    alias_elements: list[evidence_ir.EvidenceElement],
    source_name: str,
) -> list[dict]:
    """束ねた相手（同じ内容の別要素）ごとの出典を、並びの順に作る。"""
    extra_citations = []
    for alias in alias_elements:
        alias_piece = element_piece._element_piece(
            alias,
            elements,
            [],
            source_name,
            context_labels._element_section_path(ir, ctx, alias),
            include_native_metadata=True,
        )
        if alias_piece is not None:
            extra_citations.append(record_base._citation(alias_piece))
    return extra_citations


def _split_element_pieces(
    raw_piece: dict,
    element: evidence_ir.EvidenceElement,
    source_name: str,
    section_path: list[str],
) -> list[dict]:
    """要素 1 つの片を、本文の長さに応じて分割した片の並びにする（分割しないときは元の片だけ）。"""
    exact = raw_piece["exact"]
    spans = text_split._split_exact(exact, text_split._split_budget(raw_piece.get("state_tail", ""))) if exact else [(0, 0, "")]
    pieces: list[dict] = []
    if len(spans) == 1:
        pieces = [raw_piece]
    else:
        metadata_tail = raw_piece.get("metadata_tail", "")
        state_tail = raw_piece.get("state_tail", "")
        markdown_tail = raw_piece.get("markdown_tail", "")
        for index, (start, end, part) in enumerate(spans):
            semantic = (
                f"原本「{Path(source_name).name}」の{'の'.join(section_path)}にある"
                f"{element.type}内容（{index + 1}/{len(spans)}）:\n{text_split._continued_part(exact, start, end)}"
            )
            markdown = semantic
            if index == 0:
                # relation 叙述文/Excel ノート KV/状態 KV/shape-fill asset 説明は要素 1 件につき 1 回で足りるため、
                # 分割後の先頭 chunk にだけ引き継ぐ（markdown 固有の画像リンク等は `markdown_tail` で復元する）。
                semantic += metadata_tail
                markdown += metadata_tail + markdown_tail
            else:
                # 状態・重なり・前面/背面図形の行は要素全体の観測なので、後続の片にも付ける（relation 叙述文などは先頭だけ）。
                semantic += state_tail
                markdown += state_tail
            pieces.append({
                **raw_piece,
                "semantic": semantic,
                "markdown": markdown,
                "exact": part,
                "text_span": {"start": start, "end": end, "index": index + 1, "count": len(spans)},
                **identifiers._extract_identifier_metadata(
                    exact,
                    field_label="",
                    evidence_id=element.element_id,
                    locator=element.locator,
                    match_start=start,
                    match_end=end,
                ),
            })
    return pieces
