"""文書の読み取りの出力の固定（`_doc_read_golden`）の合成のケース（Word・PowerPoint・PDF・先頭バイト）。

開発用データで通らない経路を、原本をコードで作って通す。名前・文言は架空。
"""
from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Callable

import docx
import pptx
from docx.oxml import parse_xml as docx_xml
from pptx.oxml import parse_xml as pptx_xml
from pptx.util import Inches

BEGIN = "-----BEGIN RSA PRIVATE KEY-----"
END = "-----END RSA PRIVATE KEY-----"
_W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
_MC = 'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'


# ---- Word ----

def _box_run(text: str) -> object:
    """テキストボックス（`w:pict` の中の `w:txbxContent`）を持つ run。`|` はタブ、`/` は改行にする。"""
    body = "".join("<w:tab/>" if ch == "|" else "<w:br/>" if ch == "/" else f"<w:t xml:space=\"preserve\">{ch}</w:t>"
                   for ch in text)
    return docx_xml(f"<w:r {_W}><w:pict><w:txbxContent><w:p><w:r>{body}</w:r></w:p></w:txbxContent></w:pict></w:r>")


def _fallback_run(choice: str, fallback: str) -> object:
    return docx_xml(
        f"<w:r {_W} {_MC}><mc:AlternateContent><mc:Choice Requires=\"wps\"><w:drawing><w:txbxContent><w:p><w:r>"
        f"<w:t>{choice}</w:t></w:r></w:p></w:txbxContent></w:drawing></mc:Choice><mc:Fallback><w:pict><w:txbxContent>"
        f"<w:p><w:r><w:t>{fallback}</w:t></w:r></w:p></w:txbxContent></w:pict></mc:Fallback></mc:AlternateContent></w:r>")


def _add_notes(path: Path, footnotes: list[str], endnotes: list[str]) -> Path:
    """脚注（区切りの脚注つき）と文末脚注の部品を足す。"""
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ctype = "application/vnd.openxmlformats-officedocument.wordprocessingml"

    def part(kind: str, texts: list[str]) -> bytes:
        items = [f'<w:{kind} w:type="separator" w:id="-1"><w:p><w:r><w:t>sep</w:t></w:r></w:p></w:{kind}>',
                 f'<w:{kind} w:type="continuationSeparator" w:id="0"><w:p/></w:{kind}>']
        items += [f'<w:{kind} w:id="{i}"><w:p><w:r><w:t xml:space="preserve">{t}</w:t></w:r></w:p></w:{kind}>'
                  for i, t in enumerate(texts, start=1)]
        return f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:{kind}s xmlns:w="{ns}">{"".join(items)}</w:{kind}s>'.encode()

    with zipfile.ZipFile(path) as zin:
        items = {n: zin.read(n) for n in zin.namelist()}
    items["word/footnotes.xml"] = part("footnote", footnotes)
    items["word/endnotes.xml"] = part("endnote", endnotes)
    items["[Content_Types].xml"] = items["[Content_Types].xml"].replace(b"</Types>", (
        f'<Override PartName="/word/footnotes.xml" ContentType="{ctype}.footnotes+xml"/>'
        f'<Override PartName="/word/endnotes.xml" ContentType="{ctype}.endnotes+xml"/></Types>').encode())
    items["word/_rels/document.xml.rels"] = items["word/_rels/document.xml.rels"].replace(b"</Relationships>", (
        f'<Relationship Id="rIdFn" Type="{rel}/footnotes" Target="footnotes.xml"/>'
        f'<Relationship Id="rIdEn" Type="{rel}/endnotes" Target="endnotes.xml"/></Relationships>').encode())
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zout:
        for name, data in items.items():
            zout.writestr(name, data)
    return path


def _extras_docx(path: Path) -> Path:
    """ヘッダー・フッター（種類・前と同じ・表・重なり・長すぎる文）、テキストボックス、図形、脚注を持つ文書。"""
    d = docx.Document()
    d.settings.odd_and_even_pages_header_footer = True
    first = d.sections[0]
    first.different_first_page_header_footer = True
    first.header.paragraphs[0].text = "共通のヘッダー token=SECRET1"
    first.first_page_header.paragraphs[0].text = "表紙のヘッダー"
    first.even_page_header.paragraphs[0].text = "偶数のヘッダー " + "長" * 2100
    first.footer.paragraphs[0].text = BEGIN
    first.footer.add_paragraph("MIIEowIBAAKCAQEAfooter")
    tb = first.first_page_footer.add_table(rows=2, cols=2, width=Inches(4))
    tb.cell(0, 0).text, tb.cell(1, 1).text = "版", "1.0"
    first.header._element.append(docx_xml(f"<w:p {_W}/>"))
    first.header._element[-1].append(_box_run("頭|箱/2 行目"))
    d.add_paragraph("本文の始まり")
    d.paragraphs[0]._p.append(_box_run("箱の文"))
    d.paragraphs[0]._p.append(_box_run("箱の文"))
    d.paragraphs[0]._p.append(_fallback_run("新しい箱", "古い箱"))
    d.paragraphs[0]._p.append(docx_xml(f"<w:r {_W}><w:drawing/></w:r>"))
    d.paragraphs[0]._p.append(docx_xml(f"<w:r {_W}><w:object/></w:r>"))
    d.paragraphs[0]._p.append(_box_run("   "))
    second = d.add_section()
    second.header.is_linked_to_previous = False
    second.header.paragraphs[0].text = "共通のヘッダー token=SECRET1"
    second.footer.is_linked_to_previous = False
    second.footer.paragraphs[0].text = "後ろのフッター"
    d.add_paragraph("後ろの節")
    third = d.add_section()
    third.header.is_linked_to_previous = False
    third.header.paragraphs[0].text = "共通のヘッダー token=SECRET1"
    d.save(path)
    return _add_notes(path, ["脚注の本文", "鍵 " + BEGIN, "   ", "長い脚注 " + "注" * 2100], ["文末の注"])


def _many_extras_docx(path: Path) -> Path:
    """ヘッダー・フッター・テキストボックス・脚注がそれぞれ 50 件を超える文書。"""
    d = docx.Document()
    d.settings.odd_and_even_pages_header_footer = True
    for s in range(9):
        sec = d.sections[0] if s == 0 else d.add_section()
        sec.different_first_page_header_footer = True
        for kind in ("header", "first_page_header", "even_page_header", "footer", "first_page_footer",
                     "even_page_footer"):
            part = getattr(sec, kind)
            part.is_linked_to_previous = False
            part.paragraphs[0].text = f"節{s}の{kind}"
        d.add_paragraph(f"節{s}の本文")
    for k in range(55):
        d.paragraphs[0]._p.append(_box_run(f"箱{k}"))
    d.save(path)
    return _add_notes(path, [f"脚注{k}" for k in range(55)], [])


def _docx_extras(run) -> None:
    dr = run.dr
    p = _extras_docx(run.path("x.docx"))
    run.call("default", dr.docx_paragraphs, run.open(p))
    run.call("default+clean", dr.docx_paragraphs, run.open(p), clean=run.clean)
    run.call("second-window", dr.docx_paragraphs, run.open(p), start=1)
    m = _many_extras_docx(run.path("m.docx"))
    run.call("many", dr.docx_paragraphs, run.open(m))
    run.call("many+clean", dr.docx_paragraphs, run.open(m), clean=run.clean)


def _tables_docx(path: Path) -> Path:
    """入れ子の表（深さ・行数の上限を超える）・縦の結合・鍵ブロックが段落と表にまたがる文書。"""
    d = docx.Document()
    d.add_paragraph("前置き " + BEGIN)
    outer = d.add_table(rows=2, cols=2)
    outer.cell(0, 0).text = "A" * 80
    cell = outer.cell(0, 1)
    cell.text = "外"
    for depth in range(4):
        inner = cell.add_table(rows=2, cols=2)
        inner.cell(0, 0).text = f"深さ{depth + 2}"
        inner.cell(1, 1).text = f"右下{depth + 2}"
        cell = inner.cell(1, 0)
    long_inner = outer.cell(1, 1).add_table(rows=210, cols=1)
    for ri in range(210):
        long_inner.cell(ri, 0).text = f"内{ri}"
    merged = d.add_table(rows=3, cols=2)
    merged.cell(0, 0).merge(merged.cell(2, 0)).text = END + " 後"
    merged.cell(0, 1).text = BEGIN
    merged.cell(1, 1).text = "B" * 90
    merged.cell(2, 1).text = END
    d.add_paragraph("中ほど")
    for ti in range(22):
        t = d.add_table(rows=52, cols=1)
        for ri in range(52):
            t.cell(ri, 0).text = f"T{ti}R{ri}"
    d.add_paragraph("末尾 password=SECRET2")
    d.save(path)
    return path


def _docx_tables(run) -> None:
    dr = run.dr
    p = _tables_docx(run.path("t.docx"))
    run.call("default", dr.docx_paragraphs, run.open(p))
    for label, kwargs in (("default", {}), ("tables20", {"table_start": 20}), ("rows50", {"table_start": 3, "table_row_start": 50}),
                          ("count1", {"count": 1})):
        run.call(f"{label}+clean", dr.docx_paragraphs, run.open(p), clean=run.clean, **kwargs)
    for label, kwargs in (("start2", {"start": 2}), ("text-args", {"start": "x", "count": "y", "table_start": "z"}),
                          ("negative", {"start": -3, "count": 0, "table_start": -1, "table_row_start": -2}),
                          ("past-end", {"start": 50, "table_start": 40})):
        run.call(label, dr.docx_paragraphs, run.open(p), **kwargs)


def _docx_time(run) -> None:
    """Word の時間切れ（段落の走査・表の行の走査・最後の確かめ）と期限切れ。"""
    dr = run.dr
    d = docx.Document()
    for k in range(70):
        d.add_paragraph(f"段落{k}")
    t = d.add_table(rows=300, cols=1)
    for ri in range(300):
        t.cell(ri, 0).text = f"行{ri}"
    d.add_paragraph("最後")
    p = run.path("long.docx")
    d.save(p)
    for k in (1, 2, 3):
        with run.fail_at(k):
            run.call(f"over{k}", dr.docx_paragraphs, run.open(p))
        with run.fail_at(k):
            run.call(f"over{k}+clean", dr.docx_paragraphs, run.open(p), count=1, clean=run.clean)
    run.call("tail-window", dr.docx_paragraphs, run.open(p), start=69, count=5)
    with run.expired_deadline():
        run.call("deadline", dr.docx_paragraphs, run.open(p))
    broken = run.path("broken.docx")
    broken.write_bytes(b"not an office zip")
    run.call("broken", dr.docx_paragraphs, run.open(broken))
    other = run.path("other.docx")
    with zipfile.ZipFile(other, "w") as zf:
        zf.writestr("readme.txt", "架空の zip")
    run.call("not-docx", dr.docx_paragraphs, run.open(other))


def _partial_notes_docx(path: Path) -> Path:
    """読める脚注の部品の後ろに、壊れた脚注の部品（XML として読めない）をもう 1 つ持つ文書。"""
    _add_notes(path, [f"脚注{k}" for k in range(52)], [])
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with zipfile.ZipFile(path) as zin:
        items = {n: zin.read(n) for n in zin.namelist()}
    items["word/broken_notes.xml"] = b"<w:footnotes"
    items["[Content_Types].xml"] = items["[Content_Types].xml"].replace(
        b"</Types>", b'<Override PartName="/word/broken_notes.xml" ContentType="application/octet-stream"/></Types>')
    items["word/_rels/document.xml.rels"] = items["word/_rels/document.xml.rels"].replace(b"</Relationships>", (
        f'<Relationship Id="rIdZz" Type="{rel}/footnotes" Target="broken_notes.xml"/></Relationships>').encode())
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zout:
        for name, data in items.items():
            zout.writestr(name, data)
    return path


def _docx_partial(run) -> None:
    """入れ子の表のセルと外のセルにまたがる鍵ブロック・伏せ字に通す順、途中で読めなくなった脚注（読めた分と読めない印の両方）。"""
    dr = run.dr
    d = docx.Document()
    d.add_paragraph("前置き")
    outer = d.add_table(rows=1, cols=2)
    outer.cell(0, 0).text = "左 token=SECRET3"
    cell = outer.cell(0, 1)
    cell.text = "外 " + BEGIN
    inner = cell.add_table(rows=2, cols=2)
    inner.cell(0, 0).text = "内の上 MIIEowIBAAKCAQEAinner"
    inner.cell(0, 1).text = END + " 内の後ろ SECRET4"
    inner.cell(1, 1).text = "内の下 SECRET5"
    d.add_paragraph("末尾 SECRET6")
    p = run.path("partial.docx")
    d.save(p)
    _partial_notes_docx(p)
    run.call("default", dr.docx_paragraphs, run.open(p))
    run.call("default+clean", dr.docx_paragraphs, run.open(p), clean=run.clean)


# ---- PowerPoint ----

_P = 'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
_A = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
_R = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
_DGM = 'xmlns:dgm="http://schemas.openxmlformats.org/drawingml/2006/diagram"'


def _smartart_frame(shape_id: int, rid: str | None) -> object:
    rel_ids = f'<dgm:relIds {_DGM} {_R} r:dm="{rid}" r:lo="" r:qs="" r:cs=""/>' if rid else ""
    return pptx_xml(
        f'<p:graphicFrame {_P} {_A}><p:nvGraphicFramePr><p:cNvPr id="{shape_id}" name="図{shape_id}"/>'
        '<p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr><p:xfrm><a:off x="0" y="0"/><a:ext cx="10" cy="10"/>'
        f'</p:xfrm><a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/diagram">{rel_ids}'
        '</a:graphicData></a:graphic></p:graphicFrame>')


def _diagram_part(slide, name: str, words: list[str]) -> str:
    from pptx.opc.package import Part
    from pptx.opc.packuri import PackURI
    pts = "".join(f'<dgm:pt modelId="{i}"><dgm:t><a:bodyPr/><a:p><a:r><a:t>{w}</a:t></a:r></a:p></dgm:t></dgm:pt>'
                  for i, w in enumerate(words, start=1))
    blob = f'<dgm:dataModel {_DGM} {_A}><dgm:ptLst>{pts}</dgm:ptLst></dgm:dataModel>'.encode()
    part = Part(PackURI(f"/ppt/diagrams/{name}.xml"),
                "application/vnd.openxmlformats-officedocument.drawingml.diagramData+xml", slide.part.package, blob)
    return slide.part.relate_to(part, "http://schemas.openxmlformats.org/officeDocument/2006/relationships/diagramData")


def _shapes_pptx(path: Path, picture: Path) -> Path:
    """グループ（深さの上限を超える）・表・グラフ・SmartArt（文字あり・なし・参照切れ）・画像・種類の分からない図形・ノート。"""
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    group = slide.shapes.add_group_shape()
    group.shapes.add_textbox(0, 0, Inches(1), Inches(1)).text_frame.text = "グループの文 " + BEGIN
    current = group
    for depth in range(9):
        current = current.shapes.add_group_shape()
        current.shapes.add_textbox(0, 0, Inches(1), Inches(1)).text_frame.text = f"深さ{depth + 2}"
    table = slide.shapes.add_table(2, 2, 0, 0, Inches(3), Inches(1)).table
    table.cell(0, 0).text, table.cell(1, 1).text = "MIIEowIBAAKCAQEAtable", END + " 表の後"
    data = CategoryChartData()
    data.categories = ["上期", "下期"]
    data.add_series("売上", (1, 2))
    data.add_series("費用", (3, 4))
    chart = slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, 0, 0, Inches(3), Inches(2), data).chart
    chart.has_title = True
    chart.chart_title.text_frame.text = "月次の推移"
    plain = CategoryChartData()
    plain.categories = ["A"]
    plain.add_series("", (1,))
    slide.shapes.add_chart(XL_CHART_TYPE.PIE, 0, 0, Inches(2), Inches(2), plain)
    tree = slide.shapes._spTree
    tree.append(_smartart_frame(40, _diagram_part(slide, "data1", ["受付", "審査", "token=SECRET3"])))
    tree.append(_smartart_frame(41, _diagram_part(slide, "data2", [])))
    tree.append(_smartart_frame(42, None))
    tree.append(_smartart_frame(43, "rId999"))
    tree.append(pptx_xml(f'<p:sp {_P} {_A}><p:nvSpPr><p:cNvPr id="50" name="謎"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>'
                         '<p:spPr/></p:sp>'))
    slide.shapes.add_picture(str(picture), 0, 0)
    slide.notes_slide.notes_text_frame.text = "ノート 0123456789"
    second = prs.slides.add_slide(prs.slide_layouts[1])
    second.shapes.title.text = "二枚目"
    prs.save(path)
    return path


def _picture(path: Path) -> Path:
    from PIL import Image
    Image.new("RGB", (4, 4), (10, 20, 30)).save(path)
    return path


def _pptx_shapes(run) -> None:
    dr = run.dr
    p = _shapes_pptx(run.path("s.pptx"), _picture(run.path("i.png")))
    run.call("default", dr.pptx_slides, run.open(p))
    run.call("default+clean", dr.pptx_slides, run.open(p), clean=run.clean)
    run.call("second+clean", dr.pptx_slides, run.open(p), "2", clean=run.clean)
    broken = run.path("broken.pptx")
    broken.write_bytes(b"not an office zip")
    run.call("broken", dr.pptx_slides, run.open(broken))
    other = run.path("other.pptx")
    with zipfile.ZipFile(other, "w") as zf:
        zf.writestr("readme.txt", "架空の zip")
    run.call("not-pptx", dr.pptx_slides, run.open(other))


def _pages_pptx(path: Path, count: int) -> Path:
    """1 枚目で始まり 3 枚目で閉じる鍵ブロック・55 枚目で始まる鍵ブロックを持つ `count` 枚のスライド。"""
    texts = {1: "前 " + BEGIN, 2: "MIIEowIBAAKCAQEAslide", 3: END + " 後", 55: BEGIN, 56: "本文の続き"}
    prs = pptx.Presentation()
    for no in range(1, count + 1):
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
        box.text_frame.text = texts.get(no, f"スライド{no} SECRET{no}")
        if no % 7 == 0:
            slide.notes_slide.notes_text_frame.text = f"ノート{no}"
    prs.save(path)
    return path


_PAGE_ARGS = (None, "", "1-10", "2", "1,60", "55-57", "54,56", "3-1", "1,3,99,x", "99", "0,x", "1-25", "58-61")


def _pptx_pages(run) -> None:
    dr = run.dr
    p = _pages_pptx(run.path("p.pptx"), 60)
    for pages in _PAGE_ARGS:
        run.call(f"pages[{pages}]", dr.pptx_slides, run.open(p), pages)
        run.call(f"pages[{pages}]+clean", dr.pptx_slides, run.open(p), pages, clean=run.clean)
    for k in (1, 2, 30, 52):
        with run.fail_at(k):
            run.call(f"over{k}", dr.pptx_slides, run.open(p), "55-57", clean=run.clean)
    with run.expired_deadline():
        run.call("deadline", dr.pptx_slides, run.open(p), "2")


# ---- PDF ----

def _pdf(path: Path, pages: list[dict]) -> Path:
    """文字・画像・図形を持つ PDF を直接組む（各ページ `{"lines": [...], "image": bool, "rects": 数}`）。"""
    objs: list[bytes] = [b"", b""]
    font = len(objs) + 1
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    img = len(objs) + 1
    objs.append(b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray /BitsPerComponent 8 "
                b"/Length 1 >>\nstream\n\x80\nendstream")
    kids = []
    for pg in pages:
        ops = []
        if pg.get("lines"):
            size, lead = pg.get("font", 8), pg.get("leading", 10)
            ops.append(f"BT /F1 {size} Tf {lead} TL 5 780 Td " + " ".join(f"({ln}) Tj T*" for ln in pg["lines"]) + " ET")
        if pg.get("image"):
            ops.append("q 50 0 0 50 100 100 cm /Im1 Do Q")
        ops.extend(f"{100 + 5 * k} 100 20 20 re S" for k in range(pg.get("rects", 0)))
        data = "\n".join(ops).encode("latin-1")
        objs.append(b"<< /Length %d >>\nstream\n" % len(data) + data + b"\nendstream")
        content = len(objs)
        objs.append(("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents %d 0 R "
                     "/Resources << /Font << /F1 %d 0 R >> /XObject << /Im1 %d 0 R >> >> >>" % (content, font, img)).encode())
        kids.append(len(objs))
    objs[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objs[1] = ("<< /Type /Pages /Kids [%s] /Count %d >>" % (" ".join(f"{k} 0 R" for k in kids), len(kids))).encode()
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    path.write_bytes(bytes(out))
    return path


def _pdf_marks(run) -> None:
    """文字層の無いページの区別・画像と図形の件数・ページ画像の案内・長いページの続き・開けない PDF。"""
    dr = run.dr
    p = _pdf(run.path("m.pdf"), [
        {"lines": ["hello SECRET4"], "image": True}, {"image": True}, {}, {"rects": 1}, {"lines": ["flow"], "rects": 12},
        {"lines": ["abcdefghij" * 20] * 150, "font": 1, "leading": 4}, {"lines": ["second 1234567"]}])
    run.call("default", dr.pdf_pages, run.open(p))
    run.call("all+clean", dr.pdf_pages, run.open(p), "1-7", clean=run.clean)
    with run.env(SHERPA_MCP_IMAGE_INPUT="0"):
        run.call("no-image-input", dr.pdf_pages, run.open(p), "1-7")
    for offset in (None, 0, 20000, 29990, 40000, "x", -5):
        run.call(f"offset[{offset}]", dr.pdf_pages, run.open(p), "6", text_offset=offset)
    run.call("offset+clean", dr.pdf_pages, run.open(p), "6", clean=run.clean, text_offset=20000)
    run.call("offset-multi", dr.pdf_pages, run.open(p), "6-7", text_offset=5)
    for pages in ("9", "2,9,abc", "0", None, "", "1-5", "7-1"):
        run.call(f"pages[{pages}]", dr.pdf_pages, run.open(p), pages)
    broken = run.path("broken.pdf")
    broken.write_bytes(b"%PDF-1.4\nnot really")
    run.call("broken", dr.pdf_pages, run.open(broken))
    with run.env(SHERPA_DOC_READ_MAX_BYTES="10"):
        run.call("size", dr.pdf_pages, run.open(p))


def _pdf_lookback(run) -> None:
    """選んだページより前の鍵ブロックの先読み（記号の無いページは抽出を省く）・離れた区間・時間切れ。"""
    dr = run.dr
    pages = [{"lines": [f"page {i}"]} for i in range(1, 61)]
    pages[9] = {"lines": [BEGIN, "MIIEabc"]}
    pages[20] = {}
    keyed = _pdf(run.path("k.pdf"), pages)
    plain = _pdf(run.path("p.pdf"), [{"lines": [f"page {i}"]} for i in range(1, 61)])
    for label, path in (("keyed", keyed), ("plain", plain)):
        for spec in ("55", "1,60", "52-55", "8-12", "60"):
            run.call(f"{label}[{spec}]", dr.pdf_pages, run.open(path), spec)
            run.call(f"{label}[{spec}]+clean", dr.pdf_pages, run.open(path), spec, clean=run.clean)
    for k in (1, 3, 40):
        with run.fail_at(k):
            run.call(f"over{k}", dr.pdf_pages, run.open(keyed), "52-55", clean=run.clean)
    with run.expired_deadline():
        run.call("deadline", dr.pdf_pages, run.open(keyed), "2")


# ---- 先頭バイト ----

def _file_head(run) -> None:
    """符号化（UTF-8・BOM つき・CP932・EUC-JP・判定できないバイト）・途中で切れる文字・伏せ字・引数・読めない入力・大きさ。"""
    dr = run.dr
    text = "架空の設定\npassword=hunter2\n" + BEGIN + "\nMIIEowIBAAKCAQEAhead\n" + END + "\n末尾 SECRET5 0123456\n"
    samples = {"utf8": text.encode("utf-8"), "bom": b"\xef\xbb\xbf" + text.encode("utf-8"), "cp932": text.encode("cp932"),
               "euc": text.encode("euc_jp"), "binary": bytes(range(256)) * 4, "empty": b"", "ascii": b"plain ascii\n" * 20}
    for name, raw in samples.items():
        path = run.path(f"{name}.txt")
        path.write_bytes(raw)
        run.call(name, dr.file_head, run.open(path))
        run.call(f"{name}+clean", dr.file_head, run.open(path), clean=run.clean)
        run.call(f"{name}-cut", dr.file_head, run.open(path), max_bytes=13)
    path = run.path("utf8.txt")
    for cap in (0, None, "x", -1, 1, 4):
        run.call(f"cap[{cap}]", dr.file_head, run.open(path), max_bytes=cap)
    failing = run.open(path)

    def boom(_n=-1):
        raise OSError("読めない")

    failing.read = boom
    run.call("read-fails", dr.file_head, failing)
    run.call("bytesio", dr.file_head, io.BytesIO(samples["utf8"]))
    with run.env(SHERPA_DOC_READ_MAX_BYTES="10"):
        run.call("size", dr.file_head, run.open(path))
    with run.env(SHERPA_DOC_READ_MAX_BYTES="nope"):
        run.call("size-invalid", dr.file_head, run.open(path), max_bytes=20)


SYNTHETIC: dict[str, Callable] = {
    "docx_extras": _docx_extras,
    "docx_tables": _docx_tables,
    "docx_time": _docx_time,
    "docx_partial": _docx_partial,
    "pptx_shapes": _pptx_shapes,
    "pptx_pages": _pptx_pages,
    "pdf_marks": _pdf_marks,
    "pdf_lookback": _pdf_lookback,
    "file_head": _file_head,
}
