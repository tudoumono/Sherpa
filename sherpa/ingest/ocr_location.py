"""読む画像の一覧（`.ocr_route.json`）へ入れる、画像の場所と文書の種別を Evidence から決める。
OCR の側は Evidence を引き直さず、ここで決めた値を仕事の行から読む。
設計: docs/design/rag.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

import bisect
from typing import Any

from . import evidence_ir


SCAN_PDF = "scan_pdf"            # どのページにも文字の層が無い PDF
PDF = "pdf"
IMAGE = "image"                  # 単体の画像ファイル
_IMAGE_FILE_TYPES = frozenset({"png", "jpg", "jpeg"})
_PARAGRAPH_TYPES = frozenset({"paragraph", "heading"})
_HINT_MAX_CHARS = 40


def document_kind(ir: evidence_ir.EvidenceIR, text_pages: set[int]) -> str | None:
    """文書の種別。スキャン PDF・PDF・単体の画像のどれでもなければ None。"""
    file_type = (ir.source.file_type or "").lower()
    if file_type in _IMAGE_FILE_TYPES:
        return IMAGE
    if file_type != "pdf":
        return None
    pages = {item.locator.page for item in ir.elements if item.type == "page" and isinstance(item.locator.page, int)}
    return SCAN_PDF if pages and not (pages & text_pages) else PDF


def paragraph_index(ir: evidence_ir.EvidenceIR) -> dict[str, tuple[list[int], list[str]]]:
    """部品ごとの、文字のある段落の（並びの番号の列, 手がかりの文字の列）。並びの番号の昇順。"""
    by_part: dict[str, list[tuple[int, str]]] = {}
    for item in ir.elements:
        if item.type not in _PARAGRAPH_TYPES or not isinstance(item.value, str):
            continue
        hint = " ".join(item.value.split())[:_HINT_MAX_CHARS]
        if hint:
            by_part.setdefault(item.locator.part, []).append((item.order, hint))
    return {part: ([o for o, _ in sorted(rows)], [h for _, h in sorted(rows)]) for part, rows in by_part.items()}


def _nearby_paragraph(element: evidence_ir.EvidenceElement,
                      paragraphs: dict[str, tuple[list[int], list[str]]]) -> str | None:
    """同じ部品で、画像の直前（無ければ直後）の段落の手がかり。"""
    found = paragraphs.get(element.locator.part)
    if not found:
        return None
    orders, hints = found
    at = bisect.bisect_right(orders, element.order)
    return hints[at - 1] if at > 0 else hints[0]


def locate(element: evidence_ir.EvidenceElement | None, *, text_pages: set[int],
           paragraphs: dict[str, tuple[list[int], list[str]]]) -> dict[str, Any]:
    """画像 1 つの場所（シートとセル範囲・ページ・スライド・近くの段落）。取れなければ空。"""
    if element is None:
        return {}
    locator = element.locator
    place: dict[str, Any] = {}
    if locator.sheet:
        place["sheet"] = locator.sheet
        if locator.cell_range:
            place["cell_range"] = locator.cell_range
    if isinstance(locator.page, int):
        place["page"] = locator.page
        if locator.page not in text_pages:
            place["scanned"] = True
    if isinstance(locator.slide, int):
        place["slide"] = locator.slide
    if not place:
        hint = _nearby_paragraph(element, paragraphs)
        if hint:
            place["paragraph"] = hint
    return place
