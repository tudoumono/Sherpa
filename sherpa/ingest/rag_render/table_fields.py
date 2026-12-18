"""表のセルを項目に分け、行ごとの record の片にまとめる。"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from .. import evidence_ir
from . import base, identifiers, excel_values, notes


def _left_label_map(
    cells: list[evidence_ir.EvidenceElement],
) -> dict[str, evidence_ir.EvidenceElement]:
    candidates: dict[tuple[int, int], list[evidence_ir.EvidenceElement]] = defaultdict(list)
    for cell in cells:
        row, column = base._cell_row_column(cell)
        row_span = cell.locator.extension.get("row_span", 1)
        row_span = row_span if isinstance(row_span, int) and row_span > 0 else 1
        if row is None or column is None or not base._value_text(cell.value):
            continue
        if column + 1 != 2 and row_span <= 1:
            continue
        for covered_row in range(row, row + row_span):
            candidates[(covered_row, column + 1)].append(cell)
    result: dict[str, evidence_ir.EvidenceElement] = {}
    for target in cells:
        row, column = base._cell_row_column(target)
        if row is None or column is None:
            continue
        labels = candidates.get((row, column), [])
        if labels:
            result[target.element_id] = min(labels, key=lambda item: base._cell_row_column(item)[1] or 0)
    return result


def _table_layout(
    ir: evidence_ir.EvidenceIR,
    table_id: str,
    cells: list[evidence_ir.EvidenceElement],
) -> tuple[dict[int, str], dict[str, list[dict]]]:
    """縦結合ラベルによる論理blockと、連続/分離の配置関係を決定的に作る。"""
    rows = sorted({row for cell in cells if (row := base._cell_row_column(cell)[0]) is not None})
    block_by_row: dict[int, str] = {}
    merged_anchor_by_row: dict[int, str | None] = {}
    anchors_by_row: dict[int, list[evidence_ir.EvidenceElement]] = defaultdict(list)
    for cell in cells:
        cell_row, column = base._cell_row_column(cell)
        row_span = cell.locator.extension.get("row_span", 1)
        row_span = row_span if isinstance(row_span, int) and row_span > 0 else 1
        if cell_row is None or column is None or row_span <= 1:
            continue
        for covered_row in range(cell_row, cell_row + row_span):
            anchors_by_row[covered_row].append(cell)
    for row in rows:
        anchors = anchors_by_row.get(row, [])
        anchor = min(anchors, key=lambda item: base._cell_row_column(item)[1] or 0) if anchors else None
        merged_anchor_by_row[row] = anchor.element_id if anchor else None
        block_by_row[row] = base._stable_id(
            "logical-block", ir.source.content_hash, table_id, anchor.element_id if anchor else f"row:{row}")

    relations_by_evidence: dict[str, list[dict]] = defaultdict(list)
    left_labels = _left_label_map(cells)
    by_column: dict[int, list[evidence_ir.EvidenceElement]] = defaultdict(list)
    for cell in cells:
        row, column = base._cell_row_column(cell)
        if row is not None and column is not None and base._value_text(cell.value):
            by_column[column].append(cell)
    for column_cells in by_column.values():
        ordered = sorted(column_cells, key=lambda item: (base._cell_row_column(item)[0] or 0, item.order))
        for source, target in zip(ordered, ordered[1:], strict=False):
            source_row, _ = base._cell_row_column(source)
            target_row, _ = base._cell_row_column(target)
            if source_row is None or target_row != source_row + 1:
                continue
            relation_type = None
            basis: list[str] = []
            if (merged_anchor_by_row[source_row] is not None
                    and merged_anchor_by_row[source_row] == merged_anchor_by_row[target_row]):
                relation_type = "continues"
                basis = ["same_table", "same_column", "shared_vertical_merged_label"]
            else:
                source_label = left_labels.get(source.element_id)
                target_label = left_labels.get(target.element_id)
                if source_label is not None and target_label is not None and source_label.element_id != target_label.element_id:
                    relation_type = "separate"
                    basis = ["same_table", "same_column", "distinct_left_labels"]
            if relation_type is None:
                continue
            relation = {
                "type": relation_type,
                "source_id": source.element_id,
                "target_id": target.element_id,
                "source_locator": base._compact_locator(source.locator),
                "target_locator": base._compact_locator(target.locator),
                "confidence": 1.0,
                "basis": basis,
            }
            relations_by_evidence[source.element_id].append(relation)
            relations_by_evidence[target.element_id].append(relation)
    return block_by_row, dict(relations_by_evidence)


def _field_piece(
    cell: evidence_ir.EvidenceElement,
    label: str,
    span_index: int,
    span_count: int,
    start: int,
    end: int,
    exact: str,
    layout_relations: list[dict],
    *,
    allow_record_identity: bool = False,
    identifier_metadata: dict[str, Any] | None = None,
    excel_metadata: Any = excel_values._UNSET,
    shown: str | None = None,
    relation_lines: list[Any] | None = None,
    overlay_lines: list[str] | None = None,
    state_extension: dict[str, Any] | None = None,
) -> dict:
    """セル1片の検索・表示用の項目を作る。`relation_lines` はこのセルが端になる関係（覆い）の行。`shown` は本文と body に書く文字（状態の括りの途中で切れた片は `_continued_part` で閉じ・開き直したもの）。
    `exact`・`start`・`end` は原本の文字範囲のまま（`text_span` と識別子の位置に使う）。
    `overlay_lines` は重なる図形の文字の行（状態の行の後ろ）。`state_extension` は状態の行に使う extension（既定はセル自身）。
    """
    row, column = base._cell_row_column(cell)
    field_label = label or "記載値"
    shown = exact if shown is None else shown
    if excel_metadata is excel_values._UNSET:
        excel_metadata = excel_values._excel_value_metadata(cell)
    if span_count > 1:
        semantic = f"{field_label}（{span_index + 1}/{span_count}）:\n{shown}"
    else:
        semantic = f"{field_label}: 「{shown}」"
    for relation in layout_relations:
        if relation["type"] == "continues":
            semantic += "（同じ縦結合ラベル内の前後記載と連続）"
        elif relation["type"] == "separate":
            semantic += "（隣接行と左ラベルが異なる別項目）"
    occlusion_lines = notes._occlusion_kv_lines(
        cell.extension if state_extension is None else state_extension, relation_lines=relation_lines)
    occlusion_lines.extend(overlay_lines or ())
    material = (span_index == 0 and excel_metadata is not None and excel_values._excel_value_is_material(excel_metadata))
    if span_index == 0:
        semantic += excel_values._excel_value_note(excel_metadata, material)
    if occlusion_lines:
        semantic += "\n" + "\n".join(occlusion_lines)
    exact_lines = [f"{field_label}: {shown}"]
    if material:
        exact_lines.extend([
            f"{field_label}のExcel原値: {base._value_text(excel_metadata.get('raw_value'))}",
            f"{field_label}のExcel書式: {base._value_text(excel_metadata.get('number_format'))}",
            f"{field_label}のExcel表示状態: {base._value_text(excel_metadata.get('display_status'))}",
        ])
        if excel_metadata.get("formula") is not None:
            exact_lines.append(f"{field_label}のExcel数式: {base._value_text(excel_metadata.get('formula'))}")
    exact_lines.extend(occlusion_lines)
    if identifier_metadata is None:
        identifier_metadata = identifiers._extract_identifier_metadata(
            exact,
            field_label=label,
            evidence_id=cell.element_id,
            locator=cell.locator,
            text_offset=start,
            allow_record_identity=allow_record_identity,
        )
    piece = {
        "semantic": semantic,
        "markdown": semantic,
        "exact": "\n".join(exact_lines),
        "observation_line_count": sum(line.count("\n") + 1 for line in occlusion_lines),
        "evidence_id": cell.element_id,
        "locator": base._compact_cell_locator(cell.locator),
        "header_path": label.split(" > ") if label else [],
        "row": row,
        "column": column,
        "text_span": (
            {"start": start, "end": end, "index": span_index + 1, "count": span_count}
            if span_count > 1 else None
        ),
        "relations": layout_relations,
        **identifier_metadata,
    }
    return piece


def _append_observation_lines(piece: dict, lines: list[str]) -> None:
    """片の本文の後ろに観測の行（重なる図形の行など）を足す。"""
    if not lines:
        return
    tail = "\n" + "\n".join(lines)
    piece["semantic"] += tail
    piece["markdown"] += tail
    piece["exact"] += tail
    piece["observation_line_count"] = (piece.get("observation_line_count") or 0) + len(lines)


def _pack_row(pieces: list[dict], context_prefix: str) -> list[list[dict]]:
    groups: list[list[dict]] = []
    current: list[dict] = []
    current_chars = len(context_prefix)
    for piece in pieces:
        piece_chars = len(piece["semantic"])
        if current and current_chars + 1 + piece_chars > base.MAX_GROUP_CHARS:
            groups.append(current)
            current = []
            current_chars = len(context_prefix)
        current.append(piece)
        current_chars += piece_chars + (1 if current_chars else 0)
    if current:
        groups.append(current)
    return groups
