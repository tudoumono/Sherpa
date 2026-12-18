"""Excel のセルに図形が重なる場面の架空の資料を決定的に作る。

再生成:
    .venv/bin/python fixtures/eval/xlsx_shape_overlay/generate_fixtures.py

openpyxl は図形を書けないので、セル・列の幅・行の高さ・結合・非表示を openpyxl で書いた後、図形の drawing の XML を
パッケージへ直接足す。zip の時刻と文書の日時は固定する。名前・値はすべて架空。

シートごとの場面:
- 塗り: 透明（塗りなし）・半透明・不透明の図形がそれぞれ 1 セルを覆う。1 つはセルの左半分だけに重なる。
- 範囲: 3 行 × 3 列にかかる図形と、表の 1 行の全部の列にかかる図形。
- 結合: 結合セル（B2:C3）全体に重なる図形。
- グループ: グループの中の 2 つの図形が別々のセルに重なる（chOff・chExt で子の座標を写す）。
- 絶対位置: absoluteAnchor の図形が 1 セルに重なる。
- 寸法: 列の幅・行の高さを変えたシートで、oneCellAnchor の大きさ（ext）が 2 つのセルにちょうどかかる。
- 非表示: 非表示の行・列のセルに図形が重なる。
- 端: 1 セルを覆い、隣のセルに 1 割だけはみ出す図形。
- 表の外: 表の行の真横の図形と、斜め下の図形。
"""
from __future__ import annotations

import io
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from openpyxl import Workbook

_FIXED_TIMESTAMP = datetime(2020, 1, 1, tzinfo=timezone.utc)
_AUTHOR = "sherpa-fixture-generator"
_OUT = Path(__file__).resolve().parent / "inputs" / "SHAPE-OVERLAY.xlsx"

_COL = 609600          # 既定の列の幅（64 px）
_ROW = 190500          # 既定の行の高さ（15 pt）
_NS = ('xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
       'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"')
_RECT = '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
_FILLS = {
    "none": "<a:noFill/>",
    "translucent": '<a:solidFill><a:srgbClr val="FF0000"><a:alpha val="50000"/></a:srgbClr></a:solidFill>',
    "opaque": '<a:solidFill><a:srgbClr val="FFFFFF"/></a:solidFill>',
}


def _marker(tag: str, col: int, row: int, col_off: int = 0, row_off: int = 0) -> str:
    return (f"<xdr:{tag}><xdr:col>{col}</xdr:col><xdr:colOff>{col_off}</xdr:colOff>"
            f"<xdr:row>{row}</xdr:row><xdr:rowOff>{row_off}</xdr:rowOff></xdr:{tag}>")


def _textbox(object_id: int, name: str, text: str, fill: str = "none", xfrm: str = "") -> str:
    return (
        f'<xdr:sp macro="" textlink=""><xdr:nvSpPr><xdr:cNvPr id="{object_id}" name="{name}"/>'
        '<xdr:cNvSpPr txBox="1"/></xdr:nvSpPr>'
        f"<xdr:spPr>{xfrm}{_RECT}{_FILLS[fill]}</xdr:spPr>"
        f"<xdr:txBody><a:bodyPr/><a:p><a:r><a:t>{text}</a:t></a:r></a:p></xdr:txBody></xdr:sp>"
    )


def _two(start: tuple[int, int, int, int], end: tuple[int, int, int, int], body: str) -> str:
    return f"<xdr:twoCellAnchor>{_marker('from', *start)}{_marker('to', *end)}{body}<xdr:clientData/></xdr:twoCellAnchor>"


def _xfrm(x: int, y: int, cx: int, cy: int, child: tuple[int, int, int, int] | None = None) -> str:
    inner = f'<a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/>'
    if child is not None:
        inner += f'<a:chOff x="{child[0]}" y="{child[1]}"/><a:chExt cx="{child[2]}" cy="{child[3]}"/>'
    return f"<a:xfrm>{inner}</a:xfrm>"


def _table(ws, header: list[str], rows: list[list[str]]) -> None:
    ws.append(header)
    for row in rows:
        ws.append(row)


def _sheets() -> list[tuple[str, callable, str]]:
    """(シート名, セルを書く関数, drawing の中身)。"""
    def fills(ws):
        _table(ws, ["項目ID", "名称", "状態"], [[f"F{n:02d}", f"品目{n}", "使用中"] for n in range(1, 5)])

    fill_shapes = (
        _two((2, 1, 0, 0), (3, 2, 0, 0), _textbox(2, "透明の枠", "透明の注記", "none"))
        + _two((2, 2, 0, 0), (3, 3, 0, 0), _textbox(3, "半透明の枠", "半透明の注記", "translucent"))
        + _two((2, 3, 0, 0), (3, 4, 0, 0), _textbox(4, "不透明の枠", "不透明の注記", "opaque"))
        + _two((2, 4, 0, 0), (2, 5, _COL // 2, 0), _textbox(5, "一部の枠", "一部の注記", "none"))
    )

    def ranges(ws):
        _table(ws, ["項目ID", "名称", "区分", "単位", "備考"],
               [[f"R{n:02d}", f"品目{n}", "通常", "個", f"備考{n}"] for n in range(1, 8)])

    range_shapes = (
        _two((1, 2, 0, 0), (4, 5, 0, 0), _textbox(2, "範囲の枠", "この範囲は対象外", "translucent"))
        + _two((0, 6, 0, 0), (5, 7, 0, 0), _textbox(3, "行の枠", "この行は保留", "none"))
    )

    def merged(ws):
        _table(ws, ["区分", "値", "値", "備考"], [["甲", "結合の値", None, "備考甲"], ["乙", None, None, "備考乙"]])
        ws.merge_cells("B2:C3")

    merged_shapes = _two((1, 1, 0, 0), (3, 3, 0, 0), _textbox(2, "結合の枠", "結合に重なる注記", "none"))

    def group(ws):
        _table(ws, ["項目ID", "名称", "状態"], [[f"G{n:02d}", f"品目{n}", "使用中"] for n in range(1, 4)])

    child_a = _textbox(3, "子の枠1", "子の注記1", "none", _xfrm(0, 0, 1000, 1000))
    child_b = _textbox(4, "子の枠2", "子の注記2", "none", _xfrm(1000, 2000, 1000, 1000))
    group_shapes = _two((1, 1, 0, 0), (3, 4, 0, 0), (
        '<xdr:grpSp><xdr:nvGrpSpPr><xdr:cNvPr id="2" name="注記のグループ"/><xdr:cNvGrpSpPr/></xdr:nvGrpSpPr>'
        f"<xdr:grpSpPr>{_xfrm(_COL, _ROW, 2 * _COL, 3 * _ROW, (0, 0, 2000, 3000))}</xdr:grpSpPr>"
        f"{child_a}{child_b}</xdr:grpSp>"))

    def absolute(ws):
        _table(ws, ["項目ID", "名称", "状態"], [[f"A{n:02d}", f"品目{n}", "使用中"] for n in range(1, 4)])

    absolute_shapes = (
        f'<xdr:absoluteAnchor><xdr:pos x="{2 * _COL}" y="{2 * _ROW}"/><xdr:ext cx="{_COL}" cy="{_ROW}"/>'
        f'{_textbox(2, "絶対位置の枠", "絶対位置の注記", "none")}<xdr:clientData/></xdr:absoluteAnchor>'
    )

    def sizes(ws):
        _table(ws, ["項目ID", "名称", "区分", "状態"], [[f"S{n:02d}", f"品目{n}", "通常", "使用中"] for n in range(1, 4)])
        ws.column_dimensions["B"].width = 20
        ws.row_dimensions[3].height = 30

    width_b = int(((256 * 20 + int(128 / 7)) / 256) * 7) * 9525     # 20 文字＝140 px
    size_shapes = (
        f"<xdr:oneCellAnchor>{_marker('from', 1, 2)}<xdr:ext cx=\"{width_b + _COL}\" cy=\"{30 * 12700}\"/>"
        f'{_textbox(2, "寸法の枠", "寸法どおりの注記", "none")}<xdr:clientData/></xdr:oneCellAnchor>'
    )

    def hidden(ws):
        _table(ws, ["項目ID", "名称", "状態"], [[f"H{n:02d}", f"品目{n}", "使用中"] for n in range(1, 5)])
        ws.row_dimensions[3].hidden = True
        ws.column_dimensions["C"].hidden = True

    hidden_shapes = (
        _two((1, 2, 0, 0), (2, 3, 0, 0), _textbox(2, "非表示行の枠", "非表示行の注記", "none"))
        + _two((2, 3, 0, 0), (3, 4, 0, 0), _textbox(3, "非表示列の枠", "非表示列の注記", "none"))
    )

    def edge(ws):
        _table(ws, ["項目ID", "名称", "状態"], [[f"E{n:02d}", f"品目{n}", "使用中"] for n in range(1, 4)])

    edge_shapes = _two((1, 1, 0, 0), (2, 2, 0, _ROW // 10), _textbox(2, "端の枠", "端まで描いた注記", "none"))

    def outside(ws):
        _table(ws, ["項目ID", "名称", "状態"], [[f"O{n:02d}", f"品目{n}", "使用中"] for n in range(1, 4)])

    outside_shapes = (
        _two((4, 2, 0, 0), (6, 3, 0, 0), _textbox(2, "横の枠", "表の外の注記", "none"))
        + _two((4, 5, 0, 0), (6, 6, 0, 0), _textbox(3, "斜めの枠", "斜めの注記", "none"))
    )
    return [
        ("塗り", fills, fill_shapes), ("範囲", ranges, range_shapes), ("結合", merged, merged_shapes),
        ("グループ", group, group_shapes), ("絶対位置", absolute, absolute_shapes), ("寸法", sizes, size_shapes),
        ("非表示", hidden, hidden_shapes), ("端", edge, edge_shapes), ("表の外", outside, outside_shapes),
    ]


def _add_drawings(data: bytes, drawings: list[str]) -> bytes:
    """openpyxl が書いたパッケージへ、シート i の drawing（xl/drawings/drawing{i}.xml）と参照を足す。時刻は固定する。"""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        entries = {name: z.read(name) for name in z.namelist()}
    overrides = ""
    for index, body in enumerate(drawings, start=1):
        sheet = f"xl/worksheets/sheet{index}.xml"
        xml = entries[sheet].decode("utf-8")
        if "xmlns:r=" not in xml.split(">", 2)[1]:
            xml = xml.replace(
                "<worksheet ", '<worksheet xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" ', 1)
        entries[sheet] = xml.replace("</worksheet>", '<drawing r:id="rIdShape1"/></worksheet>').encode("utf-8")
        entries[f"xl/worksheets/_rels/sheet{index}.xml.rels"] = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rIdShape1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" '
            f'Target="../drawings/drawing{index}.xml"/></Relationships>').encode("utf-8")
        entries[f"xl/drawings/drawing{index}.xml"] = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><xdr:wsDr {_NS}>{body}</xdr:wsDr>').encode("utf-8")
        overrides += (f'<Override PartName="/xl/drawings/drawing{index}.xml" '
                      'ContentType="application/vnd.openxmlformats-officedocument.drawing+xml"/>')
    core = entries["docProps/core.xml"].decode("utf-8")      # openpyxl は保存の時刻を modified に書く
    entries["docProps/core.xml"] = re.sub(
        r"(<dcterms:modified[^>]*>)[^<]*", r"\g<1>2020-01-01T00:00:00Z", core).encode("utf-8")
    types = entries["[Content_Types].xml"].decode("utf-8")
    entries["[Content_Types].xml"] = types.replace("</Types>", overrides + "</Types>").encode("utf-8")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, payload in entries.items():
            info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, payload)
    return out.getvalue()


def build() -> bytes:
    wb = Workbook()
    wb.properties.creator = _AUTHOR
    wb.properties.created = _FIXED_TIMESTAMP
    wb.properties.modified = _FIXED_TIMESTAMP
    wb.properties.lastModifiedBy = _AUTHOR
    wb.remove(wb.active)
    drawings = []
    for name, write, body in _sheets():
        write(wb.create_sheet(name))
        drawings.append(body)
    buffer = io.BytesIO()
    wb.save(buffer)
    return _add_drawings(buffer.getvalue(), drawings)


def main() -> None:
    _OUT.parent.mkdir(parents=True, exist_ok=True)
    _OUT.write_bytes(build())
    print(f"wrote {_OUT}")


if __name__ == "__main__":
    main()
