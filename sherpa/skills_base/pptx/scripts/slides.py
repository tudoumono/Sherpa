"""編集可能な表紙、箇条書き、比較表を作る。"""

from io import BytesIO
from math import ceil
from pathlib import Path
from unicodedata import east_asian_width

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Inches, Pt


def _lines(text, width, size):
    capacity = max(1, int(width / Pt(size) * 1.65))
    return sum(max(1, ceil(sum(2 if east_asian_width(c) in "FWA" else 1 for c in line) / capacity))
               for line in text.split("\n"))


def _format(frame, text, size, color, bold):
    frame.word_wrap = True
    frame.auto_size = MSO_AUTO_SIZE.NONE
    frame.vertical_anchor = MSO_ANCHOR.MIDDLE
    frame.text = text
    for p in frame.paragraphs:
        p.line_spacing = 1.1
        p.space_after = Pt(0)
        for run in p.runs:
            run.font.name = "游ゴシック"
            run.font.size = Pt(size)
            run.font.bold = bold
            run.font.color.rgb = RGBColor.from_string(color)
            east = OxmlElement("a:ea")
            east.set("typeface", "游ゴシック")
            run._r.get_or_add_rPr().append(east)


def _box(deck, slide, text, top, height, size, color, bold=False):
    w, h = deck.slide_width, deck.slide_height
    if _lines(text, w * .86, size) * Pt(size * 1.4) > h * height:
        raise ValueError("見出しまたは本文を短く分けてください")
    box = slide.shapes.add_textbox(int(w * .06), int(h * top), int(w * .88), int(h * height))
    _format(box.text_frame, text, size, color, bold)
    return box


def create(title, subtitle):
    deck = Presentation()
    deck.slide_width, deck.slide_height = Inches(40 / 3), Inches(7.5)
    page = deck.slides.add_slide(deck.slide_layouts[6])
    page.background.fill.solid()
    page.background.fill.fore_color.rgb = RGBColor.from_string("10364E")
    _box(deck, page, title, .23, .31, 36, "FFFFFF", True)
    _box(deck, page, subtitle, .56, .23, 21, "8EE1D1")
    return deck


def _page(deck, title, source, notes):
    page = deck.slides.add_slide(deck.slide_layouts[6])
    _box(deck, page, title, .035, .15, 27, "10364E", True)
    if source:
        _box(deck, page, source, .88, .11, 12, "396075")
    if notes:
        page.notes_slide.notes_text_frame.text = notes
    return page


def _pages(items, capacity):
    group = []
    used = 0
    for item, weight in items:
        if weight > capacity:
            raise ValueError("長い項目を分割してください")
        if used + weight > capacity:
            yield group
            group, used = [], 0
        group.append((item, weight))
        used += weight
    if not group:
        raise ValueError("項目がありません")
    yield group


def points(deck, title, items, *, source="", notes=""):
    measured = [(text, _lines(text, deck.slide_width * .84, 21)) for text in items]
    for group in _pages(measured, 6):
        page = _page(deck, title, source, notes)
        top = .22
        for text, lines in group:
            height = .1 * lines
            _box(deck, page, "・" + text, top, height - .005, 21, "145D61", True)
            top += height


def table(deck, title, headers, rows, *, source="", notes="", weights=None):
    weights = weights or [1] * len(headers)
    width = int(deck.slide_width * .88)
    widths = [int(width * value / sum(weights)) for value in weights]

    def measure(row):
        values = [str(v) if v is not None else "" for v in row]
        lines = max(_lines(v, w - Inches(.25), 17) for v, w in zip(values, widths, strict=True))
        return values, lines

    header = measure(headers)
    for group in _pages(map(measure, rows), 7 - header[1]):
        page = _page(deck, title, source, notes)
        grid = page.shapes.add_table(len(group) + 1, len(headers), int(deck.slide_width * .06),
                                     int(deck.slide_height * .21), width, int(deck.slide_height * .61)).table
        for col, size in zip(grid.columns, widths, strict=True):
            col.width = size
        for i, (values, lines) in enumerate([header, *group]):
            grid.rows[i].height = int(deck.slide_height * .09 * lines)
            for j, value in enumerate(values):
                cell = grid.cell(i, j)
                cell.fill.solid()
                bg = "17465D" if not i else ("E0F2F0" if i % 2 else "F3F7F9")
                cell.fill.fore_color.rgb = RGBColor.from_string(bg)
                _format(cell.text_frame, value, 17, "18344B" if i else "FFFFFF", not i or not j)


def _contents(deck, allow_overlap):
    contents = []
    for number, page in enumerate(deck.slides, 1):
        boxes = []
        texts = []
        for shape in page.shapes:
            if shape.has_table:
                texts.extend(cell.text for cell in shape.table.iter_cells())
            elif shape.has_text_frame and shape.text.strip():
                texts.append(shape.text)
            else:
                continue
            x, y = shape.left, shape.top
            right, bottom = x + shape.width, y + shape.height
            if x < 0 or y < 0 or right > deck.slide_width or bottom > deck.slide_height:
                raise ValueError(f"{number} 枚目で範囲外")
            if (number, shape.shape_id) in allow_overlap:
                continue
            if any(x < r and right > l and y < b and bottom > t for l, t, r, b in boxes):
                raise ValueError(f"{number} 枚目で重なり")
            boxes.append((x, y, right, bottom))
        if not any(t.strip() for t in texts):
            raise ValueError(f"{number} 枚目に本文がありません")
        contents.append((texts, page.notes_slide.notes_text_frame.text if page.has_notes_slide else ""))
    return contents


def save(deck, path, *, allow_overlap=()):
    buffer = BytesIO()
    deck.save(buffer)
    if _contents(Presentation(buffer), allow_overlap) != _contents(deck, allow_overlap):
        raise ValueError("保存したスライドの内容が一致しません")
    with Path(path).open("xb") as output:
        output.write(buffer.getbuffer())
