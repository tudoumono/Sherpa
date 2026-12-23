"""原本の本文を位置付きの行にして順に返す。サイズ・ZIP 検査は呼び出し元で行う。"""
from __future__ import annotations

import time
from contextlib import closing
from zipfile import ZipFile

from .. import redact_keys
from . import base, failures, pdf_outline, xlsx


def _check(deadline):
    if time.monotonic() >= deadline:
        raise TimeoutError


def _single(text):
    return " ".join(text.splitlines())


def _sheet(ws, deadline, clean):
    from openpyxl.worksheet._reader import WorkSheetParser

    book = ws.parent
    title = _single(clean(ws.title))
    with ws._get_source() as src:
        # read_only の iter_rows は非表示の行・列の情報を捨てる。
        parser = WorkSheetParser(src, ws._shared_strings, data_only=True, epoch=book.epoch,
                                 date_formats=book._date_formats, timedelta_formats=book._timedelta_formats)
        hidden = None
        for number, cells in parser.parse():
            _check(deadline)
            if not 1 <= number <= xlsx._XLSX_MAX_ROWS:
                raise failures.ReadFailure("document_format")
            if hidden is None:
                hidden = set()
                for attrs in parser.column_dimensions.values():
                    if attrs.get("hidden") in ("1", "true", "on"):
                        start, end = int(attrs["min"]), int(attrs["max"])
                        if not 1 <= start <= end <= xlsx._XLSX_MAX_COLS:
                            raise failures.ReadFailure("document_format")
                        hidden.update(range(start, end + 1))
            row = parser.row_dimensions.pop(str(number), {})
            show = ws.sheet_state == "visible" and row.get("hidden") not in ("1", "true", "on")
            values = []
            size = 0
            for cell in cells:
                _check(deadline)
                if not 1 <= cell["column"] <= xlsx._XLSX_MAX_COLS:
                    raise failures.ReadFailure("document_format")
                if cell["value"] is None:
                    continue
                value = _single(clean(str(cell["value"])))
                if show and cell["column"] not in hidden:
                    size += len(value)
                    if size > xlsx._XLSX_TOTAL_CHARS_MAX:
                        raise failures.ReadFailure("document_limit")
                    values.append(value)
            if values:
                yield f"# [{title} {number}行] " + "\t".join(values)


def _excel(f, deadline, clean):
    with closing(xlsx._load_workbook(f)) as book:
        for ws in book.worksheets:
            _check(deadline)
            yield from _sheet(ws, deadline, clean)


def _word(f, deadline, clean):
    from docx.oxml.ns import qn
    from lxml import etree

    with ZipFile(f) as archive, archive.open("word/document.xml") as src:
        paragraphs = etree.iterparse(src, tag=qn("w:p"), resolve_entities=False, no_network=True)
        for number, (_, p) in enumerate(paragraphs, 1):
            _check(deadline)
            pieces = []
            for run in p.iter(qn("w:r")):
                vanish = run.find("./" + qn("w:rPr") + "/" + qn("w:vanish"))
                if vanish is not None and vanish.get(qn("w:val")) not in ("0", "false", "off"):
                    continue
                for item in run:
                    if item.tag == qn("w:t"):
                        pieces.append(item.text or "")
                    elif item.tag in (qn("w:br"), qn("w:cr"), qn("w:tab")):
                        pieces.append(" ")
            p.clear()
            while p.getprevious() is not None:
                del p.getparent()[0]
            if pieces:
                yield f"# [段落{number}] " + _single(clean("".join(pieces)))
        if paragraphs.root.tag != qn("w:document"):
            raise failures.ReadFailure("document_format")


def _shape_text(shapes, deadline):
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    for shape in shapes:
        _check(deadline)
        props = shape.element.xpath("./*/p:cNvPr")
        if any(node.get("hidden") in ("1", "true", "on") for node in props):
            continue
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from _shape_text(shape.shapes, deadline)
        elif shape.has_text_frame:
            yield shape.text
        elif shape.has_table:
            for row in shape.table.rows:
                _check(deadline)
                yield "\t".join(cell.text for cell in row.cells)


def _slides(f, deadline, clean):
    from pptx import Presentation

    for page, slide in enumerate(Presentation(f).slides, 1):
        _check(deadline)
        visible = slide.element.get("show") not in ("0", "false", "off")
        line = 0
        for text in _shape_text(slide.shapes, deadline):
            for part in text.splitlines():
                line += 1
                value = clean(part)
                if visible:
                    yield f"# [スライド{page} {line}行] {value}"


def _pdf(f, deadline, clean):
    import pypdfium2

    lock = pdf_outline._pdfium_lock
    with lock:
        pdf = pypdfium2.PdfDocument(f)
    try:
        with lock:
            count = len(pdf)
        for index in range(count):
            _check(deadline)
            with lock, closing(pdf[index]) as page, closing(page.get_textpage()) as text:
                if text.count_chars() > xlsx._XLSX_TOTAL_CHARS_MAX:
                    raise failures.ReadFailure("document_limit")
                content = text.get_text_bounded()
            for number, part in enumerate(content.splitlines(), 1):
                _check(deadline)
                yield f"# [ページ{index + 1} {number}行] {clean(part)}"
    finally:
        with lock:
            pdf.close()


def office_lines(f, ext, deadline):
    """先頭から読み、期限切れは TimeoutError、解析失敗は ValueError で通知する。"""
    readers = {"xlsx": _excel, "docx": _word, "pptx": _slides, "pdf": _pdf}
    limit = time.monotonic() + base._max_seconds()
    if deadline is not None:
        limit = min(limit, deadline)
    _check(limit)
    clean = redact_keys.KeyBlockRedactor(redact_keys.mask_orphan_key_body)
    try:
        f.seek(0)
        reader = readers[ext.lower().lstrip(".")]
        yield from reader(f, limit, clean)
        _check(limit)
    except TimeoutError:
        raise
    except Exception as exc:
        raise failures.ReadFailure(failures.classify(exc)) from None
