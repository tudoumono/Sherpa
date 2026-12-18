"""Evidence IR から Context IR を組み立てる。"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from .. import evidence_ir
from ...canonical_json import stable_id
from . import core, model, id_mentions, doc_titles, region_specs, header_rows, record_rows, continuation, row_labels


def build(ir: evidence_ir.EvidenceIR, *, source_name: str) -> model.ContextIR:
    """XLSX/DOCX/PPTX Evidence IR から Context IR を作る。他形式は文書 context だけを返す。"""
    # 旧 Office は変換後の locator を持つ。原本 identity は保ったまま、context 規則だけ OOXML 形式へ合わせる
    source_type = {"xls": "xlsx", "doc": "docx", "ppt": "pptx"}.get(
        ir.source.file_type, ir.source.file_type)
    cells = [element for element in ir.elements if element.type == "cell"]
    context, docx_outline = _context_skeleton(ir, source_type, source_name, cells)
    if source_type not in {"xlsx", "docx", "pptx", "pdf"}:
        context.element_identifier_mentions = _plain_identifier_mentions(ir)
        return context
    run = _BuildRun(ir, source_type, context, cells, docx_outline)
    for table_id, table_cells in sorted(run.by_parent.items(), key=lambda item: min(cell.order for cell in item[1])):
        _table_regions(run, table_id, table_cells)

    if source_type == "xlsx":
        row_labels._attach_row_labels(context, cells, run.label_candidates)
    context.related_records = _related_records(context)
    context.element_identifier_mentions = _element_identifier_mentions(ir, context, run.candidate_free)
    return context


def _context_skeleton(
    ir: evidence_ir.EvidenceIR,
    source_type: str,
    source_name: str,
    cells: list[evidence_ir.EvidenceElement],
) -> tuple[model.ContextIR, dict[str, tuple[str, ...]]]:
    """文書の題と DOCX の見出しの道筋を持つ、領域と record がまだ空の Context IR を作る。"""
    docx_title, docx_outline = doc_titles._docx_outline(ir) if source_type == "docx" else (None, {})
    document_titles = doc_titles._sheet_titles(cells)
    if docx_title:
        document_titles[""] = docx_title
    if source_type == "pptx":
        document_titles.update(doc_titles._pptx_titles(ir))
    if source_type == "pdf":
        document_titles.update(doc_titles._pdf_titles(ir))
    context = model.ContextIR(
        schema_version=core.CONTEXT_IR_SCHEMA_VERSION,
        analyzer_version=core.analyzer_version_for(source_type),
        source_hash=ir.source.content_hash,
        source_name=Path(source_name).name,
        document_titles=document_titles,
        element_sections=docx_outline,
    )
    return context, docx_outline


def _plain_identifier_mentions(ir: evidence_ir.EvidenceIR) -> dict[str, tuple[model.IdentifierMention, ...]]:
    """表の文脈を作らない形式で、要素ごとの識別子の言及を集める。"""
    return {
        element.element_id: mentions
        for element in ir.elements
        if (mentions := id_mentions.identifier_mentions(
            element.value,
            field_label="",
            evidence_id=element.element_id,
            locator=element.locator,
        ))
    }


class _BuildRun:
    """表ごと・領域ごとの組み立ての間に持ち回る値（表ごとのセル・表・行の見出しの候補・候補の無いセル）。"""

    def __init__(
        self,
        ir: evidence_ir.EvidenceIR,
        source_type: str,
        context: model.ContextIR,
        cells: list[evidence_ir.EvidenceElement],
        docx_outline: dict[str, tuple[str, ...]],
    ):
        self.ir = ir
        self.source_type = source_type
        self.context = context
        self.docx_outline = docx_outline
        by_parent: dict[str, list[evidence_ir.EvidenceElement]] = defaultdict(list)
        for cell in cells:
            if cell.parent_id:
                by_parent[cell.parent_id].append(cell)
        self.by_parent = by_parent
        self.tables = {
            element.element_id: element
            for element in ir.elements
            if element.type == "table"
        }
        self.label_candidates: dict[str, tuple[int, ...]] = {}
        self.candidate_free: set[str] = set()          # 識別子の候補が 1 つも無いと分かったセル（要素ごとの再走査を省く）


def _table_outline(run: _BuildRun, table_id: str) -> tuple[str, ...]:
    """表（入れ子なら親の表をたどる）が属する DOCX の見出しの道筋を返す。"""
    seen: set[str] = set()
    current = run.tables.get(table_id)
    while current is not None and current.element_id not in seen:
        seen.add(current.element_id)
        if current.element_id in run.docx_outline:
            return run.docx_outline[current.element_id]
        current = run.tables.get(current.parent_id or "")
    return ()


def _table_regions(run: _BuildRun, table_id: str, table_cells: list[evidence_ir.EvidenceElement]) -> None:
    """表 1 つを論理領域に分け、領域ごとに領域と record を足す。"""
    table = run.tables.get(table_id)
    rows = [row for cell in table_cells if (row := core._row_column(cell)[0]) is not None]
    if not rows:
        return
    min_row, max_row = min(rows), max(rows)
    for start_column, end_column, title_row, title in region_specs._region_specs(table_cells):
        _add_region(run, table_id, table, table_cells, start_column, end_column, title_row, title, min_row, max_row)


def _add_region(
    run: _BuildRun,
    table_id: str,
    table: evidence_ir.EvidenceElement | None,
    table_cells: list[evidence_ir.EvidenceElement],
    start_column: int,
    end_column: int,
    title_row: int | None,
    title: str | None,
    min_row: int,
    max_row: int,
) -> None:
    """領域 1 つの見出しを決め、領域と行ごとの record を Context IR に足す。"""
    # 足す順を変えない（つながりの判定は、それまでに足した領域を読む）
    context = run.context
    if run.source_type in {"pptx", "pdf"} and title is None and table is not None:
        title = core._text(table.extension.get("name")) or None
    region_cells = region_specs._cells_in_region(table_cells, start_column, end_column)
    header_row, confidence = header_rows._header_row(
        region_cells, start_column, end_column, title_row, max_row)
    sheet = region_cells[0].locator.sheet if region_cells else None
    title, header_row, header_paths, confidence = _region_header(
        run, region_cells, sheet, start_column, end_column, title_row, title, header_row, confidence, min_row)
    mode = "header_record" if header_row is not None else "coordinate_fallback"
    region_id = stable_id(
        "context-region", run.ir.source.content_hash, table_id, start_column, end_column, title_row, title)
    region = model.ContextRegion(
        region_id=region_id,
        table_id=table_id,
        sheet=sheet,
        start_column=start_column,
        end_column=end_column,
        start_row=min_row,
        end_row=max_row,
        title=title,
        header_row=header_row,
        header_paths=header_paths,
        mode=mode,
        confidence=confidence,
        part=table.locator.part if table is not None else None,
        table_object_id=table.locator.object_id if table is not None else None,
        section_path=_table_outline(run, table_id),
        slide=table.locator.slide if table is not None else None,
        page=table.locator.page if table is not None else None,
    )
    context.regions.append(region)
    anchor_column = region_specs._anchor_column(table_cells, title_row, title)
    if mode == "header_record" and anchor_column is not None and anchor_column > start_column:
        run.label_candidates[region_id] = tuple(range(start_column, anchor_column))
    data_start = header_row + 1 if header_row is not None else min_row
    by_row: dict[int, list[evidence_ir.EvidenceElement]] = defaultdict(list)
    for cell in region_cells:
        row, _ = core._row_column(cell)
        if row is not None and row >= data_start and core._text(cell.value):
            by_row[row].append(cell)
    for row, row_cells in sorted(by_row.items()):
        context.records.append(
            record_rows._record_for(run.ir.source.content_hash, region, row, row_cells, run.candidate_free))


def _region_header(
    run: _BuildRun,
    region_cells: list[evidence_ir.EvidenceElement],
    sheet: str | None,
    start_column: int,
    end_column: int,
    title_row: int | None,
    title: str | None,
    header_row: int | None,
    confidence: float,
    min_row: int,
) -> tuple[str | None, int | None, tuple[tuple[int, tuple[str, ...]], ...], float]:
    """領域の題・見出し行・列の見出しの道筋・確からしさを決める（前の領域の続きなら、その見出しを引き継ぐ）。"""
    predecessor = (
        continuation._continuation_predecessor(
            run.context.regions,
            region_cells,
            cells_by_table=run.by_parent,
            sheet=sheet,
            start_column=start_column,
            end_column=end_column,
            min_row=min_row,
            title=title,
            detected_header_row=header_row,
        )
        if run.source_type == "xlsx" else None
    )
    if predecessor is not None:
        title = predecessor.title
        header_row = predecessor.header_row
        header_paths = tuple(
            (column, path)
            for column, path in predecessor.header_paths
            if start_column <= column <= end_column
        )
        confidence = min(predecessor.confidence, 0.9)
    else:
        first_row_values = [
            core._text(cell.value)
            for cell in region_cells
            if core._row_column(cell)[0] == min_row and core._text(cell.value)
        ]
        if title is None and header_row == min_row and (
            header_rows._data_like_count(first_row_values) >= 2
            or header_rows._first_row_is_vertical_item_value(region_cells, start_column, end_column, min_row)
        ):
            # 先頭 data row を header と誤認した可能性が高い（継続根拠も title もない）ため座標 fallback にする
            header_row = None
            confidence = 0.0
        header_paths = (
            header_rows._header_paths(region_cells, start_column, end_column, title_row, header_row)
            if header_row is not None else ()
        )
    return title, header_row, header_paths, confidence


def _related_records(context: model.ContextIR) -> dict[str, tuple[str, ...]]:
    """同じ識別子を持つ record のうち、同じ原本行に並ぶ別の領域どうしのつながりを作る。"""
    region_by_id = {region.region_id: region for region in context.regions}
    by_identifier: dict[str, list[model.ContextRecord]] = defaultdict(list)
    for record in context.records:
        for identifier in record.identifiers:
            by_identifier[identifier].append(record)
    related: dict[str, set[str]] = defaultdict(set)
    for records in by_identifier.values():
        if len(records) < 2 or len(records) > 20:
            continue
        # 確定 link にするのは同じ原本行に並ぶ別論理領域だけ（別行 link は graph/LLM へ渡さない）
        for record in records:
            source_region = region_by_id[record.region_id]
            for target in records:
                target_region = region_by_id[target.region_id]
                if (record.record_id != target.record_id and record.row == target.row
                        and source_region.table_id == target_region.table_id
                        and record.region_id != target.region_id):
                    related[record.record_id].add(target.record_id)
    return {
        record_id: tuple(sorted(record_ids))
        for record_id, record_ids in sorted(related.items())
    }


def _element_identifier_mentions(
    ir: evidence_ir.EvidenceIR,
    context: model.ContextIR,
    candidate_free: set[str],
) -> dict[str, tuple[model.IdentifierMention, ...]]:
    """record の識別子の言及を要素ごとに集め、record に入らなかった要素は値から拾う。"""
    mentions_by_element: dict[str, list[model.IdentifierMention]] = defaultdict(list)
    for record in context.records:
        for mention in record.identifier_mentions:
            mentions_by_element[mention.evidence_id].append(mention)
    for element in ir.elements:
        if element.element_id not in mentions_by_element and element.element_id not in candidate_free:
            mentions_by_element[element.element_id].extend(id_mentions.identifier_mentions(
                element.value,
                field_label="",
                evidence_id=element.element_id,
                locator=element.locator,
            ))
    return {
        evidence_id: id_mentions._dedupe_identifier_mentions(items)
        for evidence_id, items in sorted(mentions_by_element.items())
        if items
    }
