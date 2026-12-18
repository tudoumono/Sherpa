"""Excel のセルに重なる図形の文字と数が、元のセルの値を残したまま rag.md・断片・人向け MD に添えられる。

架空の資料 `fixtures/eval/xlsx_shape_overlay/inputs/SHAPE-OVERLAY.xlsx`（生成: 同じフォルダの generate_fixtures.py）の
シートごとの場面を固定する。端が触れているだけのセルには添えない・塗りの区分に関係なく添える・同じ文字を行ごとに繰り返さない。
"""
from __future__ import annotations

import pathlib
import re

import pytest

from sherpa.ingest import evidence, evidence_ir, human_md, observation_vocab as vocab, shape_overlay
from sherpa.ingest.rag_render import api

SOURCE = pathlib.Path(__file__).resolve().parents[2] / "fixtures/eval/xlsx_shape_overlay/inputs/SHAPE-OVERLAY.xlsx"


@pytest.fixture(scope="module")
def ir() -> evidence_ir.EvidenceIR:
    return evidence.extract(SOURCE)


@pytest.fixture(scope="module")
def markdown(ir) -> str:
    return api.render(ir, source_name=SOURCE.name).markdown


def _chunks(markdown: str) -> list[str]:
    return re.split(r"^<!-- chunk:\S+ -->$", markdown, flags=re.MULTILINE)[1:]


def _row_chunk(markdown: str, sheet: str, key: str) -> str:
    (chunk,) = [c for c in _chunks(markdown) if f"シート「{sheet}」" in c and f"項目ID: 「{key}」" in c]
    return chunk


def _overlap(ir, shape_name: str, cell: str) -> evidence_ir.EvidenceRelation | None:
    elements = {e.element_id: e for e in ir.elements}
    found = [r for r in ir.relations if r.type == "overlaps"
             and elements[r.source_id].extension.get("name") == shape_name
             and elements[r.target_id].locator.cell_range == cell]
    return found[0] if found else None


def test_text_is_added_for_transparent_translucent_and_opaque_shapes(markdown):
    assert "重なっている図形：「透明の注記」（C2・セルの 100%）" in _row_chunk(markdown, "塗り", "F01")
    assert "重なっている図形：「半透明の注記」（C3・セルの 100%）" in _row_chunk(markdown, "塗り", "F02")
    opaque = _row_chunk(markdown, "塗り", "F03")
    assert "状態: 「使用中」" in opaque                                   # 覆われても元の値は残る
    assert "重なっている図形：「不透明の注記」（C4・セルの 100%）" in opaque


def test_a_partial_overlap_states_the_share_of_the_cell(ir, markdown):
    assert "重なっている図形：「一部の注記」（C5・セルの 50%）" in _row_chunk(markdown, "塗り", "F04")
    relation = _overlap(ir, "一部の枠", "C5")
    assert relation.extension["target_overlap_ratio"] == pytest.approx(0.5)
    assert relation.extension["source_overlap_ratio"] == pytest.approx(1.0)


def test_a_multi_row_shape_is_on_every_row_and_noted_once_in_the_table_note(markdown):
    note = [c for c in _chunks(markdown) if "B3:D5 に重なる図形：「この範囲は対象外」" in c]
    assert len(note) == 1 and "表 A1:E8 の上と周りの図形" in note[0]
    for key in ("R02", "R03", "R04"):
        assert _row_chunk(markdown, "範囲", key).count("重なっている図形：「この範囲は対象外」（範囲 B3:D5）") == 1
    assert "この範囲は対象外" not in _row_chunk(markdown, "範囲", "R05")
    assert markdown.count("この範囲は対象外") == 5                        # 図形自身の片・表の注記・範囲の 3 行


def test_a_shape_over_one_whole_row_is_written_once_at_the_row_head(markdown):
    row = _row_chunk(markdown, "範囲", "R06")
    assert row.count("この行に重なる図形：「この行は保留」（行 7・A〜E 列）") == 1
    assert markdown.count("この行は保留") == 2


def test_a_merged_cell_is_one_rectangle(ir, markdown):
    assert "重なっている図形：「結合に重なる注記」（B2:C3・セルの 100%）" in markdown
    relation = _overlap(ir, "結合の枠", "B2")
    assert relation.extension["target_range"] == "B2:C3"
    assert relation.extension["target_overlap_ratio"] == pytest.approx(1.0)


def test_group_children_are_placed_by_the_child_offsets(markdown):
    assert "重なっている図形：「子の注記1」（B2・セルの 100%）" in _row_chunk(markdown, "グループ", "G01")
    assert "重なっている図形：「子の注記2」（C4・セルの 100%）" in _row_chunk(markdown, "グループ", "G03")
    assert "子の注記" not in _row_chunk(markdown, "グループ", "G02")


def test_an_absolute_anchor_has_a_position(markdown):
    assert "重なっている図形：「絶対位置の注記」（C3・セルの 100%）" in _row_chunk(markdown, "絶対位置", "A02")


def test_column_widths_and_row_heights_are_read(ir, markdown):
    assert "この行に重なる図形：「寸法どおりの注記」（行 3・B〜C 列）" in _row_chunk(markdown, "寸法", "S02")
    for cell in ("B3", "C3"):
        assert _overlap(ir, "寸法の枠", cell).extension["target_overlap_ratio"] == pytest.approx(1.0)
    assert _overlap(ir, "寸法の枠", "D3") is None and _overlap(ir, "寸法の枠", "B4") is None


def test_cells_in_hidden_rows_and_columns_keep_the_shape_and_the_hidden_reason(ir, markdown):
    row = _row_chunk(markdown, "非表示", "H02")
    assert "可視性: 「行が非表示」" in row and "重なっている図形：「非表示行の注記」（B3・セルの 100%）" in row
    column = _row_chunk(markdown, "非表示", "H03")
    assert "可視性: 「列が非表示」" in column and "重なっている図形：「非表示列の注記」（C4・セルの 100%）" in column


def test_a_cell_only_touched_by_the_edge_gets_no_text(ir, markdown):
    assert "重なっている図形：「端まで描いた注記」（B2・セルの 100%）" in _row_chunk(markdown, "端", "E01")
    assert "端まで描いた注記" not in _row_chunk(markdown, "端", "E02")
    touched = _overlap(ir, "端の枠", "B3").extension                       # 数は Evidence に残る
    assert touched["target_overlap_ratio"] == pytest.approx(0.1)
    assert max(touched["target_overlap_ratio"], touched["source_overlap_ratio"]) < shape_overlay.ATTACH_MIN_RATIO


def test_a_shape_beside_the_table_is_noted_with_the_nearest_cell(ir, markdown):
    note = [c for c in _chunks(markdown) if "表の外（右側・最寄りは C3）に図形：「表の外の注記」" in c]
    assert len(note) == 1
    assert markdown.count("斜めの注記") == 1                               # 斜めの位置は図形自身の片だけ
    elements = {e.element_id: e for e in ir.elements}
    (placed,) = [r for r in ir.relations if r.type == vocab.RELATION_PLACED_ON
                 and elements[r.source_id].extension.get("name") == "横の枠"]
    assert placed.extension["table_relation"] == vocab.TABLE_OUTSIDE
    assert (placed.extension["nearest_cell"], placed.extension["side"]) == ("C3", [vocab.SIDE_RIGHT])
    assert placed.extension["geometry_basis"] and placed.extension["coordinate_system"] == "xlsx-sheet-emu"


def test_no_shape_text_is_repeated_within_a_row(markdown):
    rows = [c for c in _chunks(markdown) if "項目ID: 「" in c]
    for text in ("透明の注記", "この範囲は対象外", "この行は保留", "子の注記1", "寸法どおりの注記"):
        assert all(c.count(f"「{text}」") <= 1 for c in rows), text


def test_human_markdown_names_the_shape_text(ir):
    notes = human_md.EvidenceNotes(ir)
    lines = [line for e in ir.elements if e.type == "textbox" for line in notes.lines(e)]
    cell_lines = [line for e in ir.elements if e.type == "cell" for line in notes.lines(e)]
    assert any("文字「半透明の注記」" in line for line in cell_lines)
    assert any(line.startswith("セル C5の上に「一部の枠」（文字「一部の注記」") for line in lines)
    assert any("（文字「表の外の注記」" in line and "は表 A1:C4 の外（右側・最寄りは C3）にあります" in line for line in lines)


# ---- 日本語の既定フォント（標準の列が 72 px）の資料・行のまとまりの値 ----

_XDR_NS = ('xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
           'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"')


def _built_xlsx(path: pathlib.Path, rows: list[list[str]], anchors: str, *, font: str | None = None) -> pathlib.Path:
    """`rows` のシート 1 枚に drawing（`anchors`）を足した xlsx。`font` は既定のフォント（styles の先頭の font）の名前。"""
    import io
    import zipfile

    import openpyxl

    wb = openpyxl.Workbook()
    for row in rows:
        wb.active.append(row)
    buffer = io.BytesIO()
    wb.save(buffer)
    with zipfile.ZipFile(buffer) as z:
        entries = {name: z.read(name) for name in z.namelist()}
    if font is not None:
        entries["xl/styles.xml"] = entries["xl/styles.xml"].replace(
            b'<name val="Calibri"/>', f'<name val="{font}"/>'.encode(), 1)
    sheet = entries["xl/worksheets/sheet1.xml"].decode()
    entries["xl/worksheets/sheet1.xml"] = sheet.replace(
        "<worksheet ", '<worksheet xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" ', 1
    ).replace("</worksheet>", '<drawing r:id="rIdD1"/></worksheet>').encode()
    entries["xl/worksheets/_rels/sheet1.xml.rels"] = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rIdD1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" '
        'Target="../drawings/drawing1.xml"/></Relationships>').encode()
    entries["xl/drawings/drawing1.xml"] = f"<xdr:wsDr {_XDR_NS}>{anchors}</xdr:wsDr>".encode()
    entries["[Content_Types].xml"] = entries["[Content_Types].xml"].replace(b"</Types>", (
        b'<Override PartName="/xl/drawings/drawing1.xml" '
        b'ContentType="application/vnd.openxmlformats-officedocument.drawing+xml"/></Types>'))
    with zipfile.ZipFile(path, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return path


def _anchor(start: tuple[int, int, int], end: tuple[int, int, int], fill: str, text: str = "") -> str:
    def marker(tag, col, row, col_off):
        return (f"<xdr:{tag}><xdr:col>{col}</xdr:col><xdr:colOff>{col_off}</xdr:colOff><xdr:row>{row}</xdr:row>"
                f"<xdr:rowOff>0</xdr:rowOff></xdr:{tag}>")
    body = f"<xdr:txBody><a:bodyPr/><a:p><a:r><a:t>{text}</a:t></a:r></a:p></xdr:txBody>" if text else ""
    return (f"<xdr:twoCellAnchor>{marker('from', *start)}{marker('to', *end)}"
            '<xdr:sp><xdr:nvSpPr><xdr:cNvPr id="2" name="枠"/><xdr:cNvSpPr/></xdr:nvSpPr>'
            f'<xdr:spPr><a:prstGeom prst="rect"><a:avLst/></a:prstGeom>{fill}</xdr:spPr>{body}</xdr:sp>'
            "<xdr:clientData/></xdr:twoCellAnchor>")


_JP_ROWS = [["項目ID", "名称", "状態"], ["J01", "品目1", "使用中"], ["J02", "品目2", "使用中"]]


def test_a_shape_inside_a_wide_japanese_font_column_stays_in_that_column(tmp_path):
    """MS Pゴシック 11pt の標準の列（72 px）で、B2 の中に置いた図形（colOff 620000〜680000）は C2 に付かない。"""
    anchor = _anchor((1, 1, 620000), (1, 2, 680000), "<a:noFill/>", "列の中の注記")
    ir = evidence.extract(_built_xlsx(tmp_path / "jp.xlsx", _JP_ROWS, anchor, font="ＭＳ Ｐゴシック"))
    elements = {e.element_id: e for e in ir.elements}
    targets = sorted(elements[r.target_id].locator.cell_range for r in ir.relations if r.type == "overlaps")
    assert targets == ["B2"]
    assert "重なっている図形：「列の中の注記」（B2" in api.render(ir, source_name="jp.xlsx").markdown


def test_an_opaque_shape_over_most_of_a_wide_column_does_not_hide_the_cell(tmp_path):
    """MS Pゴシックの列で B2 の 83%（to colOff 570000）を覆う不透明の図形は、覆いの閾値 0.9 に届かず B2 を隠さない。"""
    anchor = _anchor((1, 1, 0), (1, 2, 570000), '<a:solidFill><a:srgbClr val="FFFFFF"/></a:solidFill>')
    ir = evidence.extract(_built_xlsx(tmp_path / "jp.xlsx", _JP_ROWS, anchor, font="ＭＳ Ｐゴシック"))
    cell = next(e for e in ir.elements if e.type == "cell" and e.locator.cell_range == "B2")
    assert cell.visibility == "visible"
    assert not [r for r in ir.relations if r.type == vocab.RELATION_COVERS]
    (overlap,) = [r for r in ir.relations if r.type == "overlaps"]
    assert overlap.extension["target_overlap_ratio"] == pytest.approx(570000 / (72 * 9525), abs=1e-3)


def test_an_offset_beyond_the_marker_column_is_capped(tmp_path):
    """colOff が列の幅を超えても、図形をマーカーの列の外へ出さない（Calibri の資料でも C2 に付かない）。"""
    anchor = _anchor((1, 1, 0), (1, 2, 700000), "<a:noFill/>", "はみ出す注記")
    ir = evidence.extract(_built_xlsx(tmp_path / "en.xlsx", _JP_ROWS, anchor))
    elements = {e.element_id: e for e in ir.elements}
    assert sorted(elements[r.target_id].locator.cell_range for r in ir.relations if r.type == "overlaps") == ["B2"]


def test_a_multi_row_shape_is_an_observation_line_and_leaves_every_value_of_a_wide_row(tmp_path):
    """複数の行にかかる図形は各行に観測の行として 1 行添え、8 列の行の値（列 1 を含む）は連結も切り詰めもしない。"""
    from sherpa.es import row_groups

    header = [f"列{n}" for n in range(1, 9)]
    rows = [header] + [[f"値{r}{n}の内容の欄です" for n in range(1, 9)] for r in range(1, 5)]
    anchor = _anchor((1, 2, 300000), (2, 4, 300000), "<a:noFill/>", "範囲の注記")     # 各セルの半分ほど（覆いの行は付かない）
    ir = evidence.extract(_built_xlsx(tmp_path / "wide.xlsx", rows, anchor))
    rendered = api.render(ir, source_name="wide.xlsx")
    shape_line = "重なっている図形：「範囲の注記」（範囲 B3:C4）"
    (head,) = [c for c in rendered.chunks if "値11の内容の欄です" in c["body"]]          # 範囲の外の行（まとまりの列の並び）
    columns = row_groups._row_group_columns(row_groups._row_fields(head, head["body"]))
    for r in (2, 3):
        (row,) = [c for c in rendered.chunks if f"値{r}1の内容の欄です" in c["body"]]
        fields = row_groups._row_fields(row, row["body"])
        values = [(f"列{n}", f"値{r}{n}の内容の欄です", False) for n in range(1, 9)]
        assert fields == [values[0], ("", shape_line, True), *values[1:]]        # 行の先頭の片の観測の行（値へつながない）
        line = row_groups._row_group_line(row, fields, columns)
        assert line == " | ".join([*(value for _name, value, _o in values), shape_line])   # 値は切られず、図形の行も残る
    assert rendered.markdown.count("B3:C4 に重なる図形：「範囲の注記」") == 1


def test_a_long_shape_text_is_cut_on_each_row_and_kept_whole_in_the_table_note(tmp_path):
    text = "".join(f"{n % 10}" for n in range(100))
    anchor = _anchor((1, 1, 300000), (2, 3, 300000), "<a:noFill/>", text)
    rows = [["項目ID", "名称", "状態"]] + [[f"L{n:02d}", f"品目{n}", "使用中"] for n in range(1, 5)]
    markdown = api.render(evidence.extract(_built_xlsx(tmp_path / "long.xlsx", rows, anchor)), source_name="long.xlsx").markdown
    cut = text[:shape_overlay.ROW_QUOTE_MAX_CHARS] + "…"
    for key in ("L01", "L02"):
        assert f"重なっている図形：「{cut}」（範囲 B2:C3）" in _row_chunk(markdown, "Sheet", key)
    (note,) = [c for c in _chunks(markdown) if "B2:C3 に重なる図形" in c]
    assert text[:80] in note
