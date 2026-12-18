"""行見出しを持つ表の record に、行見出しを付け足す。"""
from __future__ import annotations

from collections import defaultdict

from .. import evidence_ir
from . import core, model, record_rows


_ROW_LABEL_PREFIX = "行見出し"
_ROW_LABEL_MAX_GAP = 3


def _attach_row_labels(
    context: model.ContextIR,
    cells: list[evidence_ir.EvidenceElement],
    label_candidates: dict[str, tuple[int, ...]],
) -> None:
    """行見出しの列を左端に持つ表の右に横並びするブロック（結合セルの見出し付き）へ、行見出しの値を足す。

    足すのは、ブロックが行見出し側の領域と同じ行範囲・同じ見出し行・同じ先頭行と末尾行を持ち（途中でブロックが空の行は可）、行見出しの列が
    各データ行でどれか 1 つ埋まり、ブロック間の空き列が `_ROW_LABEL_MAX_GAP` 以内のときだけ。条件を外れたブロックは従来どおり。
    """
    if not label_candidates:
        return
    cell_at = {
        (cell.locator.sheet, row, column): cell
        for cell in cells
        if (position := core._row_column(cell))[0] is not None and position[1] is not None
        for row, column in [position]
    }
    rows_by_region: dict[str, set[int]] = defaultdict(set)
    for record in context.records:
        rows_by_region[record.region_id].add(record.row)
    by_sheet: dict[tuple[str | None, str | None], list[model.ContextRegion]] = defaultdict(list)
    for region in context.regions:
        if region.mode == "header_record" and region.sheet is not None:
            by_sheet[(region.sheet, region.part)].append(region)
    replaced: dict[str, model.ContextRegion] = {}
    used_bases: list[str] = []
    for regions in by_sheet.values():
        regions.sort(key=lambda item: (item.start_column, item.start_row))
        base: model.ContextRegion | None = None
        previous: model.ContextRegion | None = None
        for region in regions:
            if previous is not None and region.start_column - previous.end_column > _ROW_LABEL_MAX_GAP:
                base = None
            previous = region
            columns = label_candidates.get(region.region_id)
            if columns:
                base = region
                continue
            if base is None or region.title is None or region.region_id in label_candidates:
                continue
            labels = label_candidates[base.region_id]
            rows = rows_by_region[base.region_id]
            own_rows = rows_by_region[region.region_id]
            if (not rows or not own_rows or not own_rows <= rows
                    or (min(own_rows), max(own_rows)) != (min(rows), max(rows))
                    or region.header_row != base.header_row
                    or region.start_row != base.start_row or region.end_row != base.end_row
                    or any(not base.header_for(column) for column in labels)
                    or any(not any(core._text(getattr(cell_at.get((region.sheet, row, column)), "value", None))
                                   for column in labels)
                           for row in rows)):
                continue
            used_bases.append(base.region_id)
            replaced[region.region_id] = model.ContextRegion(**{
                **{name: getattr(region, name) for name in region.__dataclass_fields__},
                "header_paths": region.header_paths + tuple(
                    (column, (_ROW_LABEL_PREFIX, *base.header_for(column))) for column in labels),
                "label_columns": labels,
            })
    if not replaced:
        return
    # ブロック側と同じ言い方にそろえるため、行見出し側の領域の見出しにも「行見出し」を付ける
    for base_id in {base_id for base_id in used_bases}:
        base = next(region for region in context.regions if region.region_id == base_id)
        labels = label_candidates[base_id]
        replaced[base_id] = model.ContextRegion(**{
            **{name: getattr(base, name) for name in base.__dataclass_fields__},
            "header_paths": tuple(
                (column, (_ROW_LABEL_PREFIX, *path) if column in labels else path)
                for column, path in base.header_paths),
        })
    context.regions = [replaced.get(region.region_id, region) for region in context.regions]
    kept = [record for record in context.records if record.region_id not in replaced]
    for region in replaced.values():
        for row in sorted(rows_by_region[region.region_id]):
            columns = [*region.label_columns, *range(region.start_column, region.end_column + 1)]
            row_cells = [cell for column in columns
                         if (cell := cell_at.get((region.sheet, row, column))) is not None and core._text(cell.value)]
            kept.append(record_rows._record_for(context.source_hash, region, row, row_cells))
    context.records = kept
