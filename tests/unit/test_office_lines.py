"""原本の位置を保ち、非表示の値や鍵を混ぜない。"""
import io
import time

import docx
import openpyxl
import pptx
import pytest

from _doc_read_golden_docs import _pdf
from sherpa.original_read.office_lines import office_lines


def _read(doc, ext):
    stream = io.BytesIO()
    doc.save(stream)
    result = list(office_lines(stream, ext, time.monotonic() + 10))
    assert not stream.closed
    return result


def test_excel_hidden_and_sparse():
    book = openpyxl.Workbook()
    ws = book.active
    ws.title = "一覧"
    ws["B2"] = "除外"
    ws["C2"] = "上\n下"
    ws["A4"] = "除外"
    ws.column_dimensions["B"].hidden = True
    ws.row_dimensions[4].hidden = True
    book.create_sheet("非表示").sheet_state = "veryHidden"
    book.worksheets[1]["A1"] = "除外"
    assert _read(book, ".xlsx") == ["# [一覧 2行] 上 下"]


def test_word_key_and_table():
    doc = docx.Document()
    doc.add_paragraph("表題").add_run("除外").font.hidden = True
    doc.add_paragraph("-----BEGIN PRIVATE KEY-----")
    doc.add_table(1, 1).cell(0, 0).text = "除外"
    doc.add_paragraph("-----END PRIVATE KEY-----")
    doc.add_table(1, 1).cell(0, 0).text = "本文"
    result = _read(doc, ".docx")
    assert result[0] == "# [段落1] 表題"
    assert result[-1] == "# [段落5] 本文"
    assert "除外" not in "".join(result)


def test_slide_numbers():
    doc = pptx.Presentation()
    for n in range(2):
        slide = doc.slides.add_slide(doc.slide_layouts[6])
        if not n:
            slide.element.set("show", "0")
        hidden = slide.shapes.add_group_shape()
        hidden._element.xpath("./*/p:cNvPr")[0].set("hidden", "1")
        hidden.shapes.add_textbox(0, 0, 1000, 1000).text = "除外"
        slide.shapes.add_textbox(0, 0, 1000, 1000).text = "項目\n内容"
    assert _read(doc, ".pptx") == ["# [スライド2 1行] 項目", "# [スライド2 2行] 内容"]


def test_pdf_page(tmp_path):
    path = _pdf(tmp_path / "sample.pdf", [{}, {"lines": ["First", "Second"]}])
    with path.open("rb") as f:
        assert list(office_lines(f, ".pdf", None)) == ["# [ページ2 1行] First", "# [ページ2 2行] Second"]
        assert not f.closed


@pytest.mark.parametrize("ext", [".xlsx", ".docx", ".pptx", ".pdf"])
def test_unreadable(ext):
    with pytest.raises(TimeoutError):
        list(office_lines(io.BytesIO(), ext, 0))
    with pytest.raises(ValueError):
        list(office_lines(io.BytesIO(b"broken"), ext, None))
