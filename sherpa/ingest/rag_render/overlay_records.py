"""表に重なる図形の注記（複数の行にかかる図形・表の外の図形・行やセルに置けなかった図形の文字）を、表ごとの record にする。"""
from __future__ import annotations

from pathlib import Path

from .. import evidence_ir, observation_vocab; from ..doc_context import model
from . import base, identifiers, record_base, table_fields

KIND = "shape_overlay_note"


def _overlay_note_records(
    ir: evidence_ir.EvidenceIR,
    ctx: model.ContextIR,
    tables: dict[str, evidence_ir.EvidenceElement],
    notes_by_table: dict[str, list[tuple[str, str]]],
) -> list[dict]:
    """表 1 つにつき 1 つの record（長ければ片で分ける）。片の出典は図形。表の先頭の行の位置に並べる。"""
    elements = {element.element_id: element for element in ir.elements} if notes_by_table else {}
    first_region = {}
    for region in sorted(ctx.regions, key=lambda item: (item.start_row, item.start_column)):
        first_region.setdefault(region.table_id, region)
    records: list[dict] = []
    for table_id, entries in notes_by_table.items():
        table = tables.get(table_id)
        if table is None or not entries:
            continue
        section_path = base._section(table.locator)
        heading = observation_vocab.say("overlay_note_heading", table=table.locator.cell_range or "")
        prefix = "出所: " + " / ".join([f"原本「{Path(ctx.source_name).name}」", *section_path]) + "\n" + heading
        pieces = [
            _note_piece(elements[shape_id], line)
            for shape_id, line in dict.fromkeys(entries) if shape_id in elements
        ]
        if not pieces:
            continue
        region = first_region.get(table_id)
        start_row = region.start_row if region is not None else 0
        groups = table_fields._pack_row(pieces, prefix)
        logical_record_id = base._stable_id("logical-shape-overlay", ir.source.content_hash, table_id)
        for index, group in enumerate(groups, start=1):
            records.append(record_base._base_record(
                source_hash=ir.source.content_hash,
                kind=KIND,
                logical_record_id=logical_record_id,
                group_index=index,
                group_count=len(groups),
                section_path=section_path,
                pieces=group,
                sort_key=record_base._record_sort_key(table.locator, table.order, start_row, 0),
                context_prefix=prefix,
                parent_id=region.region_id if region is not None else None,
                source_name=Path(ctx.source_name).name,
                document_context={"source_name": Path(ctx.source_name).name, "sheet": table.locator.sheet},
            ))
    return records


def _note_piece(shape: evidence_ir.EvidenceElement, line: str) -> dict:
    return {
        "semantic": line,
        "markdown": line,
        "exact": line,
        "observation_line_count": 1,
        "evidence_id": shape.element_id,
        "locator": base._compact_locator(shape.locator),
        "header_path": [],
        "text_span": None,
        "relations": [],
        **identifiers._extract_identifier_metadata(
            line, field_label="", evidence_id=shape.element_id, locator=shape.locator),
    }
