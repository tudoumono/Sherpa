"""表（シートの領域）を record にする。"""
from __future__ import annotations

from collections import defaultdict

from .. import evidence_ir, shape_overlay; from ..doc_context import model, header_rows
from . import base, identifiers, excel_values, notes, text_split, record_base, context_labels, table_fields, overlay_records


def _context_summary_record(
    ir: evidence_ir.EvidenceIR,
    ctx: model.ContextIR,
    region: model.ContextRegion,
    cells: list[evidence_ir.EvidenceElement],
    table: evidence_ir.EvidenceElement | None,
    aliases: dict[str, list[evidence_ir.EvidenceElement]],
) -> dict | None:
    if region.header_row is None:
        return None
    context_cells = [
        cell for cell in cells
        if (row := base._cell_row_column(cell)[0]) is not None and row <= region.header_row and base._value_text(cell.value)
    ]
    if not context_cells:
        return None
    pieces = []
    for cell in sorted(context_cells, key=lambda item: (base._cell_row_column(item)[0] or 0,
                                                        base._cell_row_column(item)[1] or 0)):
        row, column = base._cell_row_column(cell)
        label = "領域見出し" if row == region.start_row else (
            "列見出し" if row == region.header_row else "領域情報")
        exact = base._value_text(cell.value)
        shown = header_rows._header_text(cell) if label == "列見出し" else exact
        piece = {
            "semantic": f"{label}: 「{shown}」",
            "markdown": f"{label}: 「{shown}」",
            "exact": f"{label}: {shown}",
            "evidence_id": cell.element_id,
            "locator": base._compact_cell_locator(cell.locator),
            "header_path": list(region.header_for(column or 0)),
            "text_span": None,
            "relations": [],
            **identifiers._extract_identifier_metadata(
                exact,
                field_label=label,
                evidence_id=cell.element_id,
                locator=cell.locator,
            ),
        }
        if cell.element_id in aliases:
            piece["extra_citations"] = [record_base._alias_citation(alias) for alias in aliases[cell.element_id]]
        pieces.append(piece)
    prefix = context_labels._context_prefix(ctx, region, None)
    logical_id = base._stable_id("context-summary", ir.source.content_hash, region.region_id)
    return record_base._base_record(
        source_hash=ir.source.content_hash,
        kind="context_summary",
        logical_record_id=logical_id,
        group_index=1,
        group_count=1,
        section_path=context_labels._region_section_path(ctx, region, cells[0].locator)
        + ([f"領域「{region.title}」"] if region.title else []),
        pieces=pieces,
        sort_key=record_base._record_sort_key((table or cells[0]).locator, (table.order if table else 0), region.start_row, 0),
        context_prefix=prefix,
        parent_id=region.region_id,
        source_name=ctx.source_name,
        document_context=context_labels._document_context(ctx, region),
        region_context=context_labels._region_context(region),
        context_confidence=region.confidence,
    )


class _TableIndex:
    """文書全体で表の record を作る間に引く索引（表ごとのセル・表・領域・行のレコード・座標からセル）。"""

    def __init__(
        self,
        ir: evidence_ir.EvidenceIR,
        ctx: model.ContextIR,
        aliases: dict[str, list[evidence_ir.EvidenceElement]],
        relation_notes: dict[str, list[str]] | None,
        overlays: shape_overlay.ShapeOverlays | None = None,
    ):
        self.ir = ir
        self.ctx = ctx
        self.aliases = aliases
        self.overlays = overlays if overlays is not None else shape_overlay.build(ir)
        self.fronts = self.overlays.fronts()
        self.pending_cells = dict(self.overlays.cell_lines)               # 置いたら外す（残りは表の注記へ）
        self.pending_rows = {key: list(lines) for key, lines in self.overlays.row_lines.items()}
        self.relation_notes = relation_notes if relation_notes is not None else notes._relation_notes(
            ir, {element.element_id: element for element in ir.elements})
        by_parent: dict[str, list[evidence_ir.EvidenceElement]] = defaultdict(list)
        for element in ir.elements:
            if element.type == "cell" and element.parent_id:
                by_parent[element.parent_id].append(element)
        self.by_parent = by_parent
        self.tables = {element.element_id: element for element in ir.elements if element.type == "table"}
        has_row_labels = any(region.label_columns for region in ctx.regions)
        self.cell_at = {
            (element.locator.sheet, row, column): element
            for element in ir.elements
            if has_row_labels and element.type == "cell"
            and (position := base._cell_row_column(element))[0] is not None and position[1] is not None
            for row, column in [position]
        }
        regions_by_table: dict[str, list[model.ContextRegion]] = defaultdict(list)
        for region in ctx.regions:
            regions_by_table[region.table_id].append(region)
        self.regions_by_table = regions_by_table
        records_by_region: dict[str, list[model.ContextRecord]] = defaultdict(list)
        for context_record in ctx.records:
            records_by_region[context_record.region_id].append(context_record)
        self.records_by_region = records_by_region


class _TableRun:
    """表 1 つの間に持ち回る値（領域・セルの位置・行ごとのセル・行のブロック ID・座標の関係・左の見出し）。"""

    def __init__(self, index: _TableIndex, table_id: str, cells: list[evidence_ir.EvidenceElement]):
        ir = index.ir
        self.table = index.tables.get(table_id)
        self.regions = sorted(index.regions_by_table.get(table_id, []), key=lambda item: item.start_column)
        has_coordinate_fallback = any(region.mode == "coordinate_fallback" for region in self.regions)
        positions = [(cell, *base._cell_row_column(cell)) for cell in cells]
        self.positions = positions
        if has_coordinate_fallback:
            self.block_by_row, self.relations_by_evidence = table_fields._table_layout(ir, table_id, cells)
            self.left_labels = table_fields._left_label_map(cells)
        else:
            rows = {row for _, row, _ in positions if row is not None}
            self.block_by_row = {
                row: base._stable_id("logical-block", ir.source.content_hash, table_id, f"row:{row}")
                for row in rows
            }
            self.relations_by_evidence = {}
            self.left_labels = {}
        cells_by_row: dict[int, list[tuple[evidence_ir.EvidenceElement, int | None]]] = defaultdict(list)
        for cell, row, column in positions:
            if row is not None:
                cells_by_row[row].append((cell, column))
        self.cells_by_row = cells_by_row
        self.table_order = self.table.order if self.table else 0


class _RegionRun:
    """領域 1 つの間に持ち回る値（列の見出しの控え・共通の見出し・同じ領域のレコードで共有する文脈）。"""

    def __init__(self, ctx: model.ContextIR, region: model.ContextRegion, field_labels: dict[int, str]):
        self.region = region
        self.field_labels = field_labels                                    # 列ごとの見出し。初めて引いた列で 1 回だけ作る
        self.common_header = context_labels._common_header_prefix(region)
        self.document_context = context_labels._document_context(ctx, region)       # 同じ領域のレコードで共有する（書き換えない）
        self.region_context = context_labels._region_context(region)


def _table_records(
    ir: evidence_ir.EvidenceIR,
    ctx: model.ContextIR,
    aliases: dict[str, list[evidence_ir.EvidenceElement]],
    relation_notes: dict[str, list[str]] | None = None,
    overlays: shape_overlay.ShapeOverlays | None = None,
) -> list[dict]:
    index = _TableIndex(ir, ctx, aliases, relation_notes, overlays)
    records: list[dict] = []
    for table_id, cells in sorted(index.by_parent.items(), key=lambda item: min(cell.order for cell in item[1])):
        table_run = _TableRun(index, table_id, cells)
        for region in table_run.regions:
            _region_records(index, table_run, region, records)
    records.extend(overlay_records._overlay_note_records(ir, ctx, index.tables, _overlay_notes(index)))
    return records


def _overlay_notes(index: _TableIndex) -> dict[str, list[tuple[str, str]]]:
    """表ごとの図形の注記。範囲・表の外の注記に、行・セルに置けなかった図形の行（見出しの行・値の無い行など）を足す。
    範囲の注記を持つ図形の行は足さない（全文が範囲の注記にある）。
    """
    notes_by_table = {table_id: list(entries) for table_id, entries in index.overlays.table_notes.items()}
    for cell_id, entries in index.pending_cells.items():
        table_id = index.overlays.cell_table.get(cell_id)
        if table_id is not None:
            notes_by_table.setdefault(table_id, []).extend(entries)
    noted = {(table_id, shape_id) for table_id, entries in notes_by_table.items() for shape_id, _line in entries}
    for (table_id, _row), lines in index.pending_rows.items():
        notes_by_table.setdefault(table_id, []).extend(
            (line.shape_id, line.line) for line in lines if (table_id, line.shape_id) not in noted)
    return notes_by_table


def _region_records(
    index: _TableIndex,
    table_run: _TableRun,
    region: model.ContextRegion,
    records: list[dict],
) -> None:
    """領域 1 つの見出しの要約の record と、行ごとの record を `records` に足す。"""
    ctx = index.ctx
    region_cells = [
        cell for cell, _, column in table_run.positions
        if column is not None and region.start_column <= column <= region.end_column
    ]
    field_labels: dict[int, str] = {}
    summary = _context_summary_record(index.ir, ctx, region, region_cells, table_run.table, index.aliases)
    if summary is not None:
        records.append(summary)
    region_run = _RegionRun(ctx, region, field_labels)
    region_records = sorted(index.records_by_region.get(region.region_id, []), key=lambda item: item.row)
    for context_record in region_records:
        _row_records(index, table_run, region_run, context_record, records)


def _row_records(
    index: _TableIndex,
    table_run: _TableRun,
    region_run: _RegionRun,
    context_record: model.ContextRecord,
    records: list[dict],
) -> None:
    """表の 1 行（文脈のレコード 1 つ）のセルの片を束ね、record に分けて `records` に足す。"""
    ctx = index.ctx
    region = region_run.region
    table = table_run.table
    row = context_record.row
    key_evidence_ids = {key.evidence_id for key in context_record.keys}
    row_cells = [
        (cell, column) for cell, column in table_run.cells_by_row.get(row, [])
        if column is not None
        and region.start_column <= column <= region.end_column
        and base._value_text(cell.value)
    ]
    cell_at = index.cell_at
    row_cells = [
        (cell, base._cell_row_column(cell)[1]) for column in region.label_columns
        if (cell := cell_at.get((region.sheet, row, column))) is not None
        and base._value_text(cell.value)
    ] + row_cells
    pieces: list[dict] = []
    for cell, column in sorted(row_cells, key=lambda item: (item[1] or 0, item[0].order)):
        _cell_pieces(index, table_run, region_run, cell, column, key_evidence_ids, pieces)
    if pieces:
        table_fields._append_observation_lines(pieces[0], _take_row_lines(index, region, row))
    prefix = context_labels._context_prefix(ctx, region, context_record, common_header=region_run.common_header)
    groups = table_fields._pack_row(pieces, prefix)
    logical_record_id = context_record.record_id
    logical_block_id = table_run.block_by_row[row]
    section_path = context_labels._region_section_path(ctx, region, (table or row_cells[0]).locator)
    if region.title:
        section_path.append(f"領域「{region.title}」")
    record_keys = [{name: getattr(key, name) for name in identifiers._RECORD_KEY_FIELDS}
                   for key in context_record.keys]
    for index_in_row, group in enumerate(groups, start=1):
        records.append(record_base._base_record(
            source_hash=index.ir.source.content_hash,
            kind="table_record" if region.mode == "header_record" else "coordinate_record",
            logical_record_id=logical_record_id,
            group_index=index_in_row,
            group_count=len(groups),
            section_path=section_path,
            pieces=group,
            sort_key=record_base._record_sort_key(
                (table or row_cells[0]).locator, table_run.table_order, row, index_in_row),
            context_prefix=prefix,
            parent_id=region.region_id,
            source_name=ctx.source_name,
            document_context=region_run.document_context,
            region_context=region_run.region_context,
            record_keys=record_keys,
            related_record_ids=list(ctx.related_records.get(context_record.record_id, ())),
            context_confidence=context_record.confidence,
        ))
        records[-1]["logical_block_id"] = logical_block_id


def _take_row_lines(index: _TableIndex, region: model.ContextRegion, row: int) -> list[str]:
    """表の行 `row` に添える図形の行のうち、列が領域 `region` にかかるものを取り出す（取り出した行は他の領域に置かない）。"""
    key = (region.table_id, row)
    pending = index.pending_rows.get(key)
    if not pending:
        return []
    taken = [line for line in pending
             if line.first_column <= region.end_column and line.last_column >= region.start_column]
    rest = [line for line in pending if line not in taken]
    if rest:
        index.pending_rows[key] = rest
    else:
        del index.pending_rows[key]
    return list(dict.fromkeys(line.line for line in taken))


def _cell_pieces(
    index: _TableIndex,
    table_run: _TableRun,
    region_run: _RegionRun,
    cell: evidence_ir.EvidenceElement,
    column: int | None,
    key_evidence_ids: set[str],
    pieces: list[dict],
) -> None:
    """セル 1 つの値を、長さに応じて分割した欄の片にして `pieces` に足す。"""
    region = region_run.region
    aliases = index.aliases
    column_key = column or 0
    field_labels = region_run.field_labels
    header = field_labels.get(column_key)
    if header is None:
        header = field_labels[column_key] = context_labels._field_label(region, column_key, region_run.common_header)
    if not header:
        label = table_run.left_labels.get(cell.element_id)
        header = base._value_text(label.value) if label is not None else "記載値"
    excel_metadata = excel_values._excel_value_metadata(cell)
    exact = excel_values._cell_render_text(cell, excel_metadata)
    cell_relation_lines = index.relation_notes.get(cell.element_id)
    state_extension = shape_overlay.cell_extension_without_front_text(cell.extension, index.fronts)
    overlay_lines = [line for _shape_id, line in index.pending_cells.pop(cell.element_id, ())]
    if len(exact) > base.MAX_TEXT_SPAN_CHARS - notes._STATE_NOTE_MAX_CHARS:
        state_lines = notes._occlusion_kv_lines(state_extension, relation_lines=cell_relation_lines) + overlay_lines
        spans = text_split._split_exact(exact, text_split._split_budget("\n" + "\n".join(state_lines) if state_lines else ""))
    else:
        spans = text_split._split_exact(exact)
    allow_identity = cell.element_id in key_evidence_ids
    for span_index, (start, end, part) in enumerate(spans):
        identifier_metadata = identifiers._extract_identifier_metadata(
            exact,
            field_label=header,
            evidence_id=cell.element_id,
            locator=cell.locator,
            allow_record_identity=allow_identity,
            match_start=start,
            match_end=end,
        )
        piece = table_fields._field_piece(
            cell, header, span_index, len(spans), start, end, part,
            (table_run.relations_by_evidence.get(cell.element_id, [])
            if region.mode == "coordinate_fallback" else []),
            allow_record_identity=allow_identity,
            identifier_metadata=identifier_metadata,
            **({"excel_metadata": excel_metadata} if span_index == 0 else {}),
            shown=text_split._continued_part(exact, start, end),
            relation_lines=cell_relation_lines,
            overlay_lines=overlay_lines,
            state_extension=state_extension,
        )
        if span_index == 0 and cell.element_id in aliases:
            piece["extra_citations"] = [
                record_base._alias_citation(alias) for alias in aliases[cell.element_id]
            ]
        pieces.append(piece)
