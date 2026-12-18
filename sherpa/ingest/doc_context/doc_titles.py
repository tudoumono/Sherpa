"""文書の題と見出しの階層（シート・Word・PowerPoint・PDF）を取り出す。"""
from __future__ import annotations

from collections import defaultdict

from .. import evidence_ir
from . import core


def _sheet_titles(cells: list[evidence_ir.EvidenceElement]) -> dict[str, str]:
    candidates: dict[str, list[tuple[int, int, int, str]]] = defaultdict(list)
    for cell in cells:
        width = core._span(cell, "column_span")
        if width < 2:
            continue
        row, column = core._row_column(cell)
        value = core._text(cell.value)
        sheet = cell.locator.sheet
        if sheet and row is not None and column is not None and value:
            candidates[sheet].append((row, -width, column, value))
    return {
        sheet: min(values)[3]
        for sheet, values in candidates.items()
    }


def _docx_outline(ir: evidence_ir.EvidenceIR) -> tuple[str | None, dict[str, tuple[str, ...]]]:
    """DOCX body の物理順から、見出し階層と各要素の所属節を作る（現行 Document IR 由来の本文要素だけで確定する）。"""
    body = [
        element for element in ir.elements
        if element.parent_id is None
        and element.extension.get("origin") == "document-ir-v2-adapter"
        and element.type in {"heading", "paragraph", "table"}
    ]
    stack: list[str] = []
    by_element: dict[str, tuple[str, ...]] = {}
    document_title: str | None = None
    for element in sorted(body, key=lambda item: item.order):
        if element.type == "heading" and (text := core._text(element.value)):
            source_map = element.locator.extension.get("document_ir_source_map", {})
            raw_level = source_map.get("level", 1) if isinstance(source_map, dict) else 1
            level = raw_level if isinstance(raw_level, int) and raw_level > 0 else 1
            stack = stack[:level - 1]
            while len(stack) < level - 1:
                stack.append("")
            stack.append(text)
            if document_title is None:
                document_title = text
        by_element[element.element_id] = tuple(item for item in stack if item)
    return document_title, by_element


def _pptx_titles(ir: evidence_ir.EvidenceIR) -> dict[str, str]:
    """各 slide のタイトル shape を、原本上端の位置と名称から決定的に選ぶ。"""
    candidates: dict[int, list[tuple[float, float, int, str]]] = defaultdict(list)
    for element in ir.elements:
        if element.type != "shape" or element.extension.get("origin") == "document-ir-v2-adapter":
            continue
        slide = element.locator.slide
        text = core._text(element.value)
        if slide is None or not text:
            continue
        bbox = element.locator.bbox or [0, 0, 0, 0]
        name = core._text(element.extension.get("name"))
        name_priority = 0 if "タイトル" in name else 1
        candidates[slide].append((name_priority, float(bbox[1]), element.order, text))
    return {
        f"slide:{slide}": min(values)[3]
        for slide, values in candidates.items()
    }


def _pdf_titles(ir: evidence_ir.EvidenceIR) -> dict[str, str]:
    """各 page 上端の positioned text を文書タイトル候補にする。"""
    candidates: dict[int, list[tuple[float, float, int, str]]] = defaultdict(list)
    for element in ir.elements:
        if element.type != "positioned_text" or element.locator.page is None:
            continue
        text = core._text(element.value)
        if not text:
            continue
        bbox = element.locator.bbox or [0, 0, 0, 0]
        candidates[element.locator.page].append((-float(bbox[3]), float(bbox[0]), element.order, text))
    return {f"page:{page}": min(values)[3] for page, values in candidates.items()}
