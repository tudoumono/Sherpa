"""前の表の続きになっている表を見つける。"""
from __future__ import annotations

from .. import evidence_ir
from . import core, model, header_rows


_CONTINUATION_MAX_ROW_GAP = 3


def _continuation_predecessor(
    regions: list[model.ContextRegion],
    cells: list[evidence_ir.EvidenceElement],
    *,
    cells_by_table: dict[str, list[evidence_ir.EvidenceElement]] | None = None,
    sheet: str | None,
    start_column: int,
    end_column: int,
    min_row: int,
    title: str | None,
    detected_header_row: int | None,
) -> model.ContextRegion | None:
    """空白行で別 table へ分断された、見出しを再掲しない縦続き領域を見つける。

    現在 segment の先頭行が header として検出され、data row らしく（数値/業務 ID を2つ以上含む）、
    直前行からの連番と ID 参照が連続するときだけ直前 header region を継承する。根拠が揃わなければ fallback する。
    """
    if title is not None or detected_header_row != min_row:
        return None
    first_row_values = [
        core._text(cell.value)
        for cell in cells
        if core._row_column(cell)[0] == min_row and core._text(cell.value)
    ]
    data_like = header_rows._data_like_count(first_row_values)
    if data_like < 2:
        return None
    candidates = [
        region for region in regions
        if region.sheet == sheet
        and region.mode == "header_record"
        and region.title is not None
        and region.start_column == start_column
        and region.end_column >= end_column
        and 0 < min_row - region.end_row <= _CONTINUATION_MAX_ROW_GAP
    ]
    if not candidates or not cells_by_table:
        return None
    predecessor = max(candidates, key=lambda region: region.end_row)
    previous_cells = cells_by_table.get(predecessor.table_id, [])
    previous_values = {
        column: core._text(cell.value)
        for cell in previous_cells
        if core._row_column(cell)[0] == predecessor.end_row
        and (column := core._row_column(cell)[1]) is not None
        and start_column <= column <= end_column
        and core._text(cell.value)
    }
    current_values = {
        column: core._text(cell.value)
        for cell in cells
        if core._row_column(cell)[0] == min_row
        and (column := core._row_column(cell)[1]) is not None
        and start_column <= column <= end_column
        and core._text(cell.value)
    }

    ordinal_continues = any(
        previous.lstrip("+-").isdigit()
        and current.lstrip("+-").isdigit()
        and int(current) == int(previous) + 1
        for column, current in current_values.items()
        if (previous := previous_values.get(column)) is not None
    )
    previous_identifiers = {value for value in previous_values.values() if core._ID_RE.fullmatch(value)}
    current_identifiers = {value for value in current_values.values() if core._ID_RE.fullmatch(value)}
    identifier_bridge = bool(previous_identifiers & current_identifiers)
    return predecessor if ordinal_continues and identifier_bridge else None
