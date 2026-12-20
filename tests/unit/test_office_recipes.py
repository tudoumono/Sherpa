from datetime import date

import pytest
from docx import Document
from openpyxl import load_workbook
from pptx import Presentation

from sherpa.skills_base.docx.scripts import report
from sherpa.skills_base.pptx.scripts import slides
from sherpa.skills_base.xlsx.scripts import ledger


def test_ledger_round_trip(tmp_path):
    path = tmp_path / "一覧.xlsx"
    headers = ["番号", "日付", "割合", "引用", "金額"]
    data = [["001", date(2025, 1, 1), 0.5, "=1+1", 30],
            dict(zip(headers, ["123456789012345678", None, None, "#REF!", 20], strict=True))]
    book = ledger.create(headers, data, formats={"割合": "0.0%"}, total="金額")
    book.active["F2"] = "=SUM(E2:E3)"
    ledger.save(book, path)
    saved = load_workbook(path)
    sheet = saved["明細"]
    assert sheet.freeze_panes == "A2" and sheet.auto_filter.ref == "A1:E3"
    assert sheet["A2"].value == "001" and sheet["A3"].value == data[1]["番号"]
    assert sheet["B2"].value.date() == data[0][1]
    assert sheet["C2"].number_format == "0.0%" and sheet["C2"].value == 0.5
    assert sheet["D2"].value == "=1+1" and sheet["D2"].data_type == sheet["D3"].data_type == "s"
    assert sheet["F2"].data_type == "f"
    assert tuple(saved["集計"].values)[1] == (2, 50)
    book.active["E2"] = 42
    with pytest.raises(ValueError):
        ledger.save(book, tmp_path / "不一致.xlsx")


def test_report_round_trip(tmp_path):
    doc = report.create("調査結果")
    path = tmp_path / "報告.docx"
    with pytest.raises(ValueError):
        report.save(doc, path)
    doc.add_heading("判定", 1)
    doc.add_paragraph("画面のみ")
    report.table(doc, ["対象", "出典"], [[i, "設計書"] for i in range(100)], [1, 2])
    report.save(doc, path)
    saved = Document(path)
    assert round(saved.sections[0].page_width.mm) == 210
    assert "PAGE" in saved.sections[0].footer._element.xml
    assert [p.text for p in saved.paragraphs] == ["調査結果", "判定", "画面のみ"]
    assert len(saved.tables[0].rows) == 101
    assert "tblHeader" in saved.tables[0].rows[0]._tr.xml


def test_editable_pages(tmp_path):
    deck = slides.create("調査結果", "上限変更")
    slides.points(deck, "判定", ["画面のみ"] * 12, source="規程", notes="補足")
    slides.table(deck, "内訳", ["対象", "根拠"], [[i, "設計書"] for i in range(15)])
    path = tmp_path / "報告.pptx"
    slides.save(deck, path)
    saved = Presentation(path)
    assert len(saved.slides) >= 5
    assert saved.slides[1].notes_slide.notes_text_frame.text == "補足"
    assert sum(len(s.table.rows) - 1 for page in saved.slides for s in page.shapes if s.has_table) == 15
    assert sum(s.text.count("画面のみ") for page in saved.slides for s in page.shapes if s.has_text_frame) == 12
    first, second = list(deck.slides[0].shapes)[:2]
    second.top = first.top
    with pytest.raises(ValueError, match="重なり"):
        slides.save(deck, tmp_path / "重複.pptx")
    second.top = deck.slide_height
    with pytest.raises(ValueError, match="範囲外"):
        slides.save(deck, tmp_path / "外.pptx")
