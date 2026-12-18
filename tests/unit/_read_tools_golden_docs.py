"""読み取りの道具の出力の固定が置く Office・PDF の原本を、ケースの指定から作る（値はすべて架空）。

- `{"kind": "docx", "paras": [...], "tables": [[[セル, ...], ...], ...], "header": 文}`
- `{"kind": "xlsx", "sheets": {名前: {"A1": 値, ...}}, "hidden_rows": {名前: [行]}, "merged": {名前: ["A1:B1"]}}`
- `{"kind": "pptx", "slides": [{"texts": [...], "notes": 文, "table": [[...]]}]}`
- `{"kind": "pdf", "pages": [{"lines": [ASCII の行]}], "wide": 真なら横長のページ}`（`_doc_read_golden_docs._pdf` で直接組む）
- `{"kind": "pdf_book", "pages": ページ数, "outline": しおりの木, "loop": 真なら循環, "fill": 真ならページを灰色で塗る}`（`tests/_scan_pdf.book_pdf` で直接組む）
"""
from __future__ import annotations

import datetime as _dt
from pathlib import Path

_WHEN = _dt.datetime(2026, 1, 2, 3, 4, 5)


def _docx(path: Path, spec: dict) -> None:
    import docx
    d = docx.Document()
    if spec.get("header"):
        d.sections[0].header.paragraphs[0].text = spec["header"]
    for text in spec.get("paras") or []:
        d.add_paragraph(text)
    for rows in spec.get("tables") or []:
        t = d.add_table(rows=len(rows), cols=max(len(r) for r in rows))
        for ri, row in enumerate(rows):
            for ci, cell in enumerate(row):
                t.cell(ri, ci).text = cell
    d.core_properties.created = d.core_properties.modified = _WHEN
    d.save(path)


def _xlsx(path: Path, spec: dict) -> None:
    import openpyxl
    wb = openpyxl.Workbook()
    first = True
    for name, cells in (spec.get("sheets") or {"Sheet1": {}}).items():
        ws = wb.active if first else wb.create_sheet()
        first = False
        ws.title = name
        for ref, value in cells.items():
            ws[ref] = value
        for r in (spec.get("hidden_rows") or {}).get(name, []):
            ws.row_dimensions[r].hidden = True
        for c in (spec.get("hidden_cols") or {}).get(name, []):
            ws.column_dimensions[c].hidden = True
        for ref in (spec.get("merged") or {}).get(name, []):
            ws.merge_cells(ref)
    wb.properties.created = wb.properties.modified = _WHEN
    wb.save(path)


def _pptx(path: Path, spec: dict) -> None:
    import pptx
    from pptx.util import Inches
    prs = pptx.Presentation()
    for s in spec.get("slides") or []:
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        for i, text in enumerate(s.get("texts") or []):
            box = slide.shapes.add_textbox(Inches(1), Inches(1 + i), Inches(4), Inches(1))
            box.text_frame.text = text
        if s.get("table"):
            rows = s["table"]
            shape = slide.shapes.add_table(len(rows), len(rows[0]), Inches(1), Inches(4), Inches(4), Inches(1))
            for ri, row in enumerate(rows):
                for ci, cell in enumerate(row):
                    shape.table.cell(ri, ci).text = cell
        if s.get("notes"):
            slide.notes_slide.notes_text_frame.text = s["notes"]
    prs.core_properties.created = prs.core_properties.modified = _WHEN
    prs.save(path)


def build(path: Path, spec: dict) -> None:
    kind = spec["kind"]
    if kind == "docx":
        _docx(path, spec)
    elif kind == "xlsx":
        _xlsx(path, spec)
    elif kind == "pptx":
        _pptx(path, spec)
    elif kind == "pdf":
        from _doc_read_golden_docs import _pdf
        _pdf(path, spec["pages"])
        if spec.get("wide"):  # 同じ長さで置き換える（xref の位置を変えない）
            path.write_bytes(path.read_bytes().replace(b"/MediaBox [0 0 612 792]", b"/MediaBox [0 0 9999 99]"))
    elif kind == "pdf_book":
        from _scan_pdf import book_pdf
        book_pdf(path, spec["pages"], outline=spec.get("outline"), loop=bool(spec.get("loop")), fill=bool(spec.get("fill")))
    else:
        raise ValueError(kind)
