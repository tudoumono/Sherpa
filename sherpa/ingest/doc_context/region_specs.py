"""シートを論理の領域に切り出す。"""
from __future__ import annotations

from collections import defaultdict

from .. import evidence_ir
from . import core


def _region_specs(
    cells: list[evidence_ir.EvidenceElement],
) -> list[tuple[int, int, int | None, str | None]]:
    positions = [(position, cell) for cell in cells if (position := core._row_column(cell))[0] is not None]
    min_row = min(position[0] for position, _ in positions)
    min_column = min(position[1] for position, _ in positions)
    max_column = max(position[1] + core._span(cell, "column_span") - 1 for position, cell in positions)
    width = max_column - min_column + 1
    anchors_by_row: dict[int, list[evidence_ir.EvidenceElement]] = defaultdict(list)
    for (row, column), cell in positions:
        if row is None or column is None or row > min_row + 4 or not core._text(cell.value):
            continue
        if core._span(cell, "column_span") >= 2:
            anchors_by_row[row].append(cell)
    title_row = None
    anchors: list[evidence_ir.EvidenceElement] = []
    for row in sorted(anchors_by_row):
        row_anchors = sorted(anchors_by_row[row], key=lambda cell: core._row_column(cell)[1] or 0)
        covered = sum(core._span(cell, "column_span") for cell in row_anchors)
        if len(row_anchors) >= 2 or covered >= max(2, int(width * 0.6)):
            title_row = row
            anchors = row_anchors
            break
    if not anchors:
        return [(min_column, max_column, None, None)]
    specs: list[tuple[int, int, int | None, str | None]] = []
    for index, anchor in enumerate(anchors):
        _, anchor_column = core._row_column(anchor)
        if anchor_column is None:
            continue
        start = min_column if index == 0 else anchor_column
        end = (anchors[index + 1].locator.extension.get("column", max_column + 1) - 1
               if index + 1 < len(anchors) else max_column)
        specs.append((start, end, title_row, core._text(anchor.value)))
    return specs or [(min_column, max_column, None, None)]


def _anchor_column(cells: list[evidence_ir.EvidenceElement], title_row: int | None, title: str | None) -> int | None:
    """ブロック見出し（結合セル）の左端の列。"""
    if title_row is None or title is None:
        return None
    columns = [column for cell in cells
               if (position := core._row_column(cell))[0] == title_row and core._text(cell.value) == title
               and core._span(cell, "column_span") >= 2 and (column := position[1]) is not None]
    return min(columns) if columns else None


def _cells_in_region(
    cells: list[evidence_ir.EvidenceElement],
    start_column: int,
    end_column: int,
) -> list[evidence_ir.EvidenceElement]:
    return [
        cell for cell in cells
        if (column := core._row_column(cell)[1]) is not None and start_column <= column <= end_column
    ]
