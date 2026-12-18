"""`sherpa/ingest/arms/ooxml_arm.py::_build_xlsx_ir` の出力の固定のケース（開発用データの原本と、openpyxl で組んで詰め直した合成の原本）。"""
from __future__ import annotations

import io

import _function_golden_ooxml as fo
import _image_builders

_RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
_EXT_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/externalLinkPath"


def targets():
    return [fo.arm()]


def _excel():
    from sherpa.ingest.ooxml import excel
    return excel


def _ext_rels(target: str) -> str:
    return (f'<?xml version="1.0"?><Relationships xmlns="{_RELS}"><Relationship Id="rId1" Type="{_EXT_REL}" '
            f'Target="{target}" TargetMode="External"/></Relationships>')


def _book(tmp):
    import openpyxl
    from openpyxl.comments import Comment
    from openpyxl.drawing.image import Image
    from openpyxl.styles import Font
    from openpyxl.workbook.defined_name import DefinedName

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "一覧"
    for row in (["品目", "数量", "単価", "金額"], ["机", 2, 15, "=B2*C2"], ["椅子", 4, 5, "=B3*C3"]):
        ws.append(row)
    ws["F1"] = "結合の見出し"
    ws.merge_cells("F1:G1")
    for coord, value in {"F2": "左", "G2": "右", "F3": "下左", "G3": "下右"}.items():
        ws[coord] = value
    ws["J10"] = "=A2&B2"
    ws.row_dimensions[1].hidden = True
    ws.row_dimensions[2].hidden = True
    ws.row_dimensions[8].hidden = True
    ws.column_dimensions["B"].hidden = True
    ws.column_dimensions["L"].hidden = True
    ws["A1"].comment = Comment("品目の注記", "作成者甲")
    ws["A2"].hyperlink = "https://example.invalid/item"
    ws["A3"].hyperlink = "#一覧!A1"
    ws["C3"].font = Font(strike=True)
    ws.add_image(Image(io.BytesIO(_image_builders.opaque_png())), "N1")
    ws.defined_names["表の範囲"] = DefinedName("表の範囲", attr_text="'一覧'!$A$1:$D$3")
    wb.defined_names["ブックの範囲"] = DefinedName("ブックの範囲", attr_text="'一覧'!$F$1:$G$3")
    hidden = wb.create_sheet("隠し")
    hidden["A1"], hidden["A2"], hidden["A3"] = "隠しの値", "隠しのリンク", "隠しの取り消し"
    hidden["A1"].comment = Comment("隠しの注記", "作成者乙")
    hidden["A2"].hyperlink = "https://example.invalid/hidden"
    hidden["A3"].font = Font(strike=True)
    hidden.sheet_state = "hidden"
    very = wb.create_sheet("深く隠し")
    very["A1"] = "画面から戻せない"
    very.sheet_state = "veryHidden"
    middle = wb.create_sheet("疎_途中")
    middle["A1"], middle["A2"] = "一行目", "二行目"
    middle["A150"].font = Font(bold=True)
    tail = wb.create_sheet("疎_末尾")
    tail["A1"], tail["A150"] = "先頭", "末尾"
    hundred = wb.create_sheet("疎_百行")
    for r in range(1, 5):
        hundred.cell(row=r, column=1, value=f"値{r}")
    hundred["A100"].font = Font(bold=True)
    edge = wb.create_sheet("疎_境目")
    for r in range(1, 6):
        edge.cell(row=r, column=1, value=f"値{r}")
    edge["A100"].font = Font(bold=True)
    wide = wb.create_sheet("幅広")
    for c in range(1, 29):
        wide.cell(row=1, column=c, value=f"列{c}")
        wide.cell(row=2, column=c, value=c)
    wide.column_dimensions["J"].hidden = True
    wide.column_dimensions["AA"].hidden = True
    return fo.repack_openpyxl(
        wb, tmp / "book.xlsx",
        extra=[("xl/externalLinks/_rels/externalLink2.xml.rels", _ext_rels("file:///架空/後の外部.xlsx")),
               ("xl/externalLinks/_rels/externalLink1.xml.rels", _ext_rels("file:///架空/先の外部.xlsx"))],
        edits={"xl/worksheets/sheet1.xml": [("<f>B2*C2</f><v></v>", "<f>B2*C2</f><v>30</v>")]})


def _interlocked(tmp):
    """外接する矩形が重なる 2 つの領域（どちらの領域も持たない空セルを 2 つの矩形が覆う）と、その空セルの上の数式。"""
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "重なり"
    for coord in ("A1", "B1", "C1", "D1", "D2", "D3", "D4"):
        ws[coord] = f"上{coord}"
    for coord in ("A3", "A5", "A6", "B6", "C6", "D6"):
        ws[coord] = f"下{coord}"
    ws["A4"] = "=A3"
    ws["B3"] = "=A3&A4"
    ws["F1"] = "離れた値"
    ws["F2"] = "=F1"
    return fo.repack_openpyxl(wb, tmp / "interlocked.xlsx", edits={"xl/worksheets/sheet1.xml": [
        ('<c r="A4"><f>A3</f><v></v></c>', '<c r="A4" t="str"><f>A3</f><v>下の計算値</v></c>')]})


def _no_sheets(tmp):
    import openpyxl
    wb = openpyxl.Workbook()
    wb.active["A1"] = "消える"
    sheets = ('<sheets><sheet xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
              'name="Sheet" sheetId="1" state="visible" r:id="rId1"/></sheets>')
    return fo.repack_openpyxl(wb, tmp / "no_sheets.xlsx", edits={"xl/workbook.xml": [(sheets, "<sheets/>")]})


def _long(tmp):
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "長い"
    for r in range(1, 8):
        ws.cell(row=r, column=1, value=f"行{r}")
    return fo.repack_openpyxl(wb, tmp / "long.xlsx")


def _patched(build, **values):
    """`excel` の定数を一時的に変えて流す（分割の予算・走査の上限）。"""
    def case(tmp):
        excel = _excel()
        saved = {k: getattr(excel, k) for k in values}
        for k, v in values.items():
            setattr(excel, k, v)
        try:
            p = build(tmp)
            return fo.full(p, p.name)
        finally:
            for k, v in saved.items():
                setattr(excel, k, v)
    return case


def _plain(build):
    def case(tmp):
        p = build(tmp)
        return fo.full(p, p.name)
    return case


def _raw(name, data: bytes):
    def case(tmp):
        p = tmp / f"{name}.xlsx"
        p.write_bytes(data)
        return fo.full(p, p.name)
    return case


CASES = {
    "synthetic/book": _plain(_book),
    "synthetic/interlocked": _plain(_interlocked),
    "synthetic/interlocked_split_budget": _patched(_interlocked, _MAX_RECT_SPLITS_PER_SHEET=0),
    "synthetic/no_sheets": _plain(_no_sheets),
    "synthetic/truncated": _patched(_long, DEFAULT_CAP_CELLS=4),
    "synthetic/not_a_zip": _raw("not_a_zip", b"not a zip file"),
    **fo.fixture_cases(".xlsx"),
}

# 1 秒近くかかるケース（印 slow）。
SLOW = {"eval/excel_ja/inputs/JPX-019.xlsx"}
