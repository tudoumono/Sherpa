"""A4 の調査文書と繰り返し見出し付きの表を作成する。"""

from io import BytesIO
from pathlib import Path

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt, RGBColor


def create(title):
    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Mm(210), Mm(297)
    section.left_margin = section.right_margin = Mm(21)
    section.top_margin = section.bottom_margin = Mm(20)
    for name, size, color in (("Normal", 10.5, "20364B"), ("Title", 23, "143F58"),
                              ("Heading 1", 15, "007871"), ("Heading 2", 12, "143F58")):
        style = doc.styles[name]
        style.font.name = "游ゴシック"
        style.font.size = Pt(size)
        style.font.color.rgb = RGBColor.from_string(color)
        fonts = style.element.get_or_add_rPr().rFonts
        fonts.attrib.pop(qn("w:eastAsiaTheme"), None)
        fonts.set(qn("w:eastAsia"), "游ゴシック")
        style.paragraph_format.keep_with_next = name != "Normal"
        style.paragraph_format.space_after = Pt(6)
        style.paragraph_format.line_spacing = 1.2
    footer = section.footer.paragraphs[0]
    footer.alignment = 2
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "PAGE")
    footer._p.append(field)
    doc.add_heading(title, 0)
    return doc


def table(doc, headers, rows, weights):
    section = doc.sections[-1]
    width = section.page_width - section.left_margin - section.right_margin
    grid = doc.add_table(rows=0, cols=len(headers))
    grid.style = "Table Grid"
    grid.autofit = False
    for column, weight in zip(grid.columns, weights, strict=True):
        column.width = int(width * weight / sum(weights))

    def append(values, header=False):
        row = grid.add_row()
        props = row._tr.get_or_add_trPr()
        props.append(OxmlElement("w:cantSplit"))
        if header:
            props.append(OxmlElement("w:tblHeader"))
        for cell, value in zip(row.cells, values, strict=True):
            p = cell.paragraphs[0]
            p.paragraph_format.space_before = Pt(4)
            p.paragraph_format.keep_with_next = header
            run = p.add_run("" if value is None else str(value))
            if header:
                shade = OxmlElement("w:shd")
                shade.set(qn("w:fill"), "17465D")
                cell._tc.get_or_add_tcPr().append(shade)
                run.bold = True
                run.font.color.rgb = RGBColor.from_string("FFFFFF")

    append(headers, True)
    for values in rows:
        append(values)
    return grid


def _contents(doc):
    paragraphs = [(p.style.name, p.text) for p in doc.paragraphs]
    tables = [tuple(tuple(c.text for c in row.cells) for row in t.rows) for t in doc.tables]
    if any(not any(v.strip() for row in t[1:] for v in row) for t in tables):
        raise ValueError("表に明細がありません")
    if not tables and not any(text.strip() and name != "Title" and not name.startswith("Heading")
                              for name, text in paragraphs):
        raise ValueError("本文がありません")
    return paragraphs, tables


def save(doc, path):
    buffer = BytesIO()
    doc.save(buffer)
    if _contents(Document(buffer)) != _contents(doc):
        raise ValueError("保存した段落または表が一致しません")
    with Path(path).open("xb") as output:
        output.write(buffer.getbuffer())
