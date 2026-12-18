"""文書・領域・見出しの文脈から、record の前置きと節の道筋を作る。"""
from __future__ import annotations

from pathlib import Path

from .. import evidence_ir; from ..doc_context import model
from . import base


def _document_context(ctx: model.ContextIR, region: model.ContextRegion) -> dict:
    title_key = (
        region.sheet
        or (f"slide:{region.slide}" if region.slide is not None else None)
        or (f"page:{region.page}" if region.page is not None else "")
    )
    title = ctx.document_titles.get(title_key)
    return {
        "source_name": ctx.source_name,
        "title": title,
        "sheet": region.sheet,
        "slide": region.slide,
        "page": region.page,
        "part": region.part,
    }


def _region_context(region: model.ContextRegion) -> dict:
    out = {
        "region_id": region.region_id,
        "title": region.title,
        "sheet": region.sheet,
        "slide": region.slide,
        "page": region.page,
        "mode": region.mode,
        "confidence": region.confidence,
    }
    if region.sheet:
        from openpyxl.utils import get_column_letter
        out["cell_range"] = (
            f"{get_column_letter(region.start_column)}{region.start_row}:"
            f"{get_column_letter(region.end_column)}{region.end_row}"
        )
    else:
        out.update({
            "part": region.part,
            "table_object_id": region.table_object_id,
            "row_range": [region.start_row, region.end_row],
            "column_range": [region.start_column, region.end_column],
        })
    if region.section_path:
        out["section_path"] = list(region.section_path)
    return out


def _common_header_prefix(region: model.ContextRegion) -> tuple[str, ...]:
    paths = [path for _, path in region.header_paths if path]
    if not paths:
        return ()
    common = list(paths[0])
    for path in paths[1:]:
        while common and tuple(path[:len(common)]) != tuple(common):
            common.pop()
        if not common:
            break
    # 全列が同じ単一見出しだけの場合はfield label自体なので親へ持ち上げない。
    return tuple(common) if any(len(path) > len(common) for path in paths) else ()


def _field_label(
    region: model.ContextRegion,
    column: int,
    common: tuple[str, ...],
) -> str:
    path = region.header_for(column)
    if common and path[:len(common)] == common:
        path = path[len(common):]
    return " > ".join(path)


def _context_prefix(
    ctx: model.ContextIR,
    region: model.ContextRegion,
    record: model.ContextRecord | None,
    *,
    common_header: tuple[str, ...] | None = None,
) -> str:
    document = _document_context(ctx, region)
    parts = [f"原本「{document['source_name']}」"]
    if document.get("title") and document["title"] != Path(document["source_name"]).stem:
        parts.append(f"文書「{document['title']}」")
    if region.sheet:
        parts.append(f"シート「{region.sheet}」")
    elif region.slide is not None:
        parts.append(f"スライド{region.slide}")
    elif region.page is not None:
        parts.append(f"ページ{region.page}")
    for heading in region.section_path:
        if heading and heading != document.get("title"):
            parts.append(f"節「{heading}」")
    if region.title and region.title != document.get("title"):
        parts.append(f"領域「{region.title}」")
    common_text = " > ".join(
        _common_header_prefix(region) if common_header is None else common_header)
    if common_text and common_text != region.title:
        parts.append(f"区分「{common_text}」")
    key_text = "、".join(
        f"{key.label.split(' > ')[-1]}「{key.value}」"
        for key in (record.keys if record else ())
    )
    if key_text:
        parts.append(key_text)
    return "出所: " + " / ".join(parts)


def _region_section_path(
    ctx: model.ContextIR,
    region: model.ContextRegion,
    locator: evidence_ir.Locator,
) -> list[str]:
    if region.part and region.part.startswith("word/"):
        document_title = ctx.document_titles.get("") or Path(ctx.source_name).stem
        section = [f"文書「{document_title}」"]
        section.extend(
            f"節「{heading}」"
            for heading in region.section_path
            if heading != document_title
        )
        if region.table_object_id is not None:
            section.append(f"表「{region.table_object_id}」")
        return section
    return base._section(locator)


def _element_section_path(
    ir: evidence_ir.EvidenceIR,
    ctx: model.ContextIR,
    element: evidence_ir.EvidenceElement,
) -> list[str]:
    if ir.source.file_type != "docx":
        return base._section(element.locator)
    document_title = ctx.document_titles.get("") or Path(ctx.source_name).stem
    headings = ctx.element_sections.get(element.element_id)
    if headings is None and element.parent_id:
        headings = ctx.element_sections.get(element.parent_id)
    section = [f"文書「{document_title}」"]
    section.extend(f"節「{heading}」" for heading in (headings or ()) if heading != document_title)
    return section
