"""原本の図形と明示された矢印だけを、要求した範囲で読む。"""
from __future__ import annotations

import hashlib
import io
import json
from zipfile import ZipFile

import openpyxl
import pptx
import pytest
from lxml import etree as ET
from PIL import Image
from pptx.enum.shapes import MSO_CONNECTOR

from sherpa import image_input, path_rules, retrieval_ledger, store, tool_dispatch, worlds


@pytest.fixture
def folder(monkeypatch, tmp_path, upstream_only_registry):
    kb = tmp_path / "kb" / "diagram"
    rag = tmp_path / "derived" / "diagram" / "rag"
    kb.mkdir(parents=True)
    rag.mkdir(parents=True)
    monkeypatch.setenv("SHERPA_KB_DIR", str(kb.parent))
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setenv(path_rules.ENV_KEY, json.dumps({"diagram": []}))
    monkeypatch.delenv("SHERPA_USE_FIXTURES", raising=False)
    monkeypatch.delenv(image_input.MCP_ENV, raising=False)
    monkeypatch.setattr(store, "get_world", lambda w: None)
    monkeypatch.setattr(store, "get_world_root", lambda w: None)
    monkeypatch.setattr(worlds, "world_dir", lambda w: kb)
    return kb, rag


def _read(doc, *, scope=None, budget=None, **args):
    tool = "pptx_slides" if doc.endswith(".pptx") else "xlsx_range"
    return tool_dispatch.run_tool(tool, {"doc_id": doc, **args}, "diagram", scope or [doc],
                                  tool_result_max_bytes=budget)[0]


def _picture(rag, doc):
    data = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(data, "PNG")
    path = rag / (doc + ".assets") / (hashlib.sha256(data.getvalue()).hexdigest() + ".png")
    path.parent.mkdir()
    path.write_bytes(data.getvalue())
    return path


def test_slide_flow_uses_the_head_arrow_and_only_the_chosen_slide(folder, monkeypatch):
    kb, rag = folder
    doc = "審査.pptx"
    image = _picture(rag, doc)
    deck = pptx.Presentation()
    page = deck.slides.add_slide(deck.slide_layouts[6])
    left = page.shapes.add_textbox(0, 0, 500000, 100000)
    left.text = "差戻し"
    right = page.shapes.add_textbox(900000, 0, 500000, 100000)
    right.text = "未承認の場合"
    edge = page.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, 500000, 50000, 900000, 50000)
    edge.begin_connect(left, 3)
    edge.end_connect(right, 1)
    ET.SubElement(edge.element.spPr.get_or_add_ln(), "{http://schemas.openxmlformats.org/drawingml/2006/main}headEnd",
                  type="triangle")
    page.shapes.add_picture(str(image), 0, 500000)
    other = deck.slides.add_slide(deck.slide_layouts[6])
    other.shapes.add_textbox(0, 0, 100000, 100000).text = "別の案件"
    deck.save(kb / doc)
    plain = _read(doc, pages="1")
    assert "diagram" not in plain and str(image) not in str(plain)
    read = _read(doc, pages="1", diagram=True)
    assert "別の案件" not in str(read)
    shapes = read["diagram"]["shapes"]
    assert [(s["id"], s["label"]) for s in shapes[:2]] == [(left.shape_id, "差戻し"), (right.shape_id, "未承認の場合")]
    assert shapes[2]["start_id"] == left.shape_id and shapes[2]["end_id"] == right.shape_id
    assert shapes[2]["arrow_at"] == ["start"]
    assert shapes[3]["open"] == {"tool": "view_image", "path": str(image)}
    assert _read(doc, scope=["別"], pages="1", diagram=True).get("error")
    monkeypatch.setenv(image_input.MCP_ENV, "0")
    blocked = _read(doc, pages="1", diagram=True)
    assert "view_image" not in str(blocked) and str(image) not in str(blocked)
    assert blocked["diagram"]["shapes"][3]["image_unverified"]


def _workbook(dest, image, *, labels=("要確認", "保留", "別の範囲"), arrow="arrow"):
    wb = openpyxl.Workbook()
    wb.active.add_image(openpyxl.drawing.image.Image(str(image)), "B3")
    raw = io.BytesIO()
    wb.save(raw)
    ns = 'xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'

    def anchor(row, shape):
        return ET.fromstring(f"""<xdr:oneCellAnchor {ns}>
        <xdr:from><xdr:col>0</xdr:col><xdr:row>{row}</xdr:row></xdr:from>
        <xdr:ext cx="90000" cy="180000"/>{shape}<xdr:clientData/></xdr:oneCellAnchor>""")

    with ZipFile(raw) as src, ZipFile(dest, "w") as dst:
        for path in src.namelist():
            data = src.read(path)
            if path == "xl/drawings/drawing1.xml":
                root = ET.fromstring(data)
                for i, text in enumerate(labels, 2):
                    root.append(anchor(i - 2, f"""<xdr:sp><xdr:nvSpPr><xdr:cNvPr id="{i}" name="箱"/>
                        <xdr:cNvSpPr/></xdr:nvSpPr><xdr:spPr/><xdr:txBody><a:bodyPr/><a:p><a:r>
                        <a:t>{text}</a:t></a:r></a:p></xdr:txBody></xdr:sp>"""))
                root.append(anchor(1, f"""<xdr:cxnSp><xdr:nvCxnSpPr><xdr:cNvPr id="5" name="線"/>
                    <xdr:cNvCxnSpPr><a:stCxn id="2" idx="0"/><a:endCxn id="3" idx="1"/></xdr:cNvCxnSpPr>
                    </xdr:nvCxnSpPr><xdr:spPr><a:ln><a:tailEnd type="{arrow}"/></a:ln></xdr:spPr></xdr:cxnSp>"""))
                data = ET.tostring(root)
            dst.writestr(path, data)


def test_sheet_with_only_shapes_limits_anchors_and_distinguishes_the_tail_arrow(folder, monkeypatch):
    kb, rag = folder
    doc = "経路.xlsx"
    image = _picture(rag, doc)
    _workbook(kb / doc, image)
    args = {"sheet": "Sheet", "range": "A1:B2"}
    assert "diagram" not in _read(doc, **args)
    read = _read(doc, **args, diagram=True)
    assert read["doc_id"] == doc and read["locator"] == "Sheet!A1:B2"
    assert retrieval_ledger.got_facts("xlsx_range", read)[0][0]["loc"] == read["locator"]
    assert "別の範囲" not in str(read) and str(image) not in str(read)
    first, second, edge = read["diagram"]["shapes"]
    assert first["anchor"] == "A1" and first["label"] == "要確認"
    assert second["anchor"] == "A2" and second["label"] == "保留"
    assert (edge["start_id"], edge["end_id"], edge["arrow_at"]) == (2, 3, ["end"])
    assert "保留" not in str(_read(doc, **args, diagram=True, max_rows=1))
    assert _read(doc, scope=["別"], **args, diagram=True).get("error")
    selected = {"sheet": "Sheet", "range": "B3:B3", "diagram": True}
    picture = _read(doc, **selected)
    assert str(image) in str(picture)
    assert retrieval_ledger.got_facts("xlsx_range", picture) == ([], 0)
    monkeypatch.setenv(image_input.MCP_ENV, "0")
    assert str(image) not in str(_read(doc, **selected))


def test_sheet_connector_order_is_not_direction_and_key_block_crosses_window(folder):
    kb, rag = folder
    doc = "照合.xlsx"
    labels = ("-----BEGIN PRIVATE KEY-----", "架空の秘密値", "-----END PRIVATE KEY-----")
    _workbook(kb / doc, _picture(rag, doc), labels=labels, arrow="none")
    read = _read(doc, sheet="Sheet", range="A2:A2", diagram=True)
    shape, edge = read["diagram"]["shapes"]
    assert shape["label"] == "[REDACTED]" and "架空の秘密値" not in str(read)
    assert edge["arrow_at"] == [] and "未確認" in read["diagram"]["notice"]


def test_sheet_without_drawings_has_no_unread_shapes(folder):
    kb, _ = folder
    doc = "目次.xlsx"
    openpyxl.Workbook().save(kb / doc)
    diagram = _read(doc, sheet="Sheet", diagram=True)["diagram"]
    assert diagram["shapes"] == [] and not diagram["partial"]


def test_implicit_range_includes_picture_and_shape_anchors_with_pagination(folder):
    kb, rag = folder
    doc = "経路.xlsx"
    image = _picture(rag, doc)
    _workbook(kb / doc, image)
    assert _read(doc, sheet="Sheet")["range"] == "A1:A1"
    read = _read(doc, sheet="Sheet", diagram=True)
    assert read["range"] == "A1:B3" and not read["truncated"]
    assert str(image) in str(read) and "別の範囲" in str(read)
    first = _read(doc, sheet="Sheet", diagram=True, max_rows=2, max_cols=1)
    assert first["range"] == "A1:A2" and first["truncated"]
    assert first["next_range"] == "A3:B3" and first["next_cols_range"] == "B1:B2"
    assert str(image) not in str(first) and "別の範囲" not in str(first)
    rest = _read(doc, sheet="Sheet", diagram=True, range=first["next_range"])
    assert str(image) in str(rest) and "別の範囲" in str(rest)
