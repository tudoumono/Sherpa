"""一覧と集計を作り、保存時に件数と合計を照合する。"""

from decimal import Decimal
from io import BytesIO
from math import ceil
from pathlib import Path
from unicodedata import east_asian_width

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


def _width(text):
    return sum(2 if east_asian_width(c) in "FWA" else 1 for c in text)


def _write(sheet, headers, rows, formats):
    line = Side(style="thin", color="CDDCE4")
    border = Border(bottom=line, right=line)
    fonts = [Font(name="游ゴシック", size=11, color="18344B"),
             Font(name="游ゴシック", size=11, bold=True, color="FFFFFF")]
    fills = [PatternFill("solid", fgColor=color) for color in ("EAF5F5", "FFFFFF", "17465D")]
    widths = [max(16, _width(h) + 6) for h in headers]
    if any(len(h) > 32767 for h in headers):
        raise ValueError("列名が長すぎます")
    sheet.append(headers)
    for data in rows:
        if isinstance(data, dict):
            if data.keys() != set(headers):
                raise ValueError("明細のキーが列名と一致しません")
            data = [data[h] for h in headers]
        if len(data) != len(headers) or all(v is None or v == "" for v in data):
            raise ValueError("空行または列数不一致")
        if any(isinstance(v, str) and len(v) > 32767 for v in data):
            raise ValueError("長文を複数行に分割してください")
        if any(type(v) is int and abs(v) >= 10**15 for v in data):
            raise ValueError("16桁以上の整数は文字列で渡してください")
        sheet.append(data)
    align = Alignment(vertical="center", wrap_text=True)
    for i, row in enumerate(sheet, 1):
        for j, cell in enumerate(row):
            value = cell.value
            if isinstance(value, str):
                cell.data_type = "s"
            cell.font = fonts[i == 1]
            cell.fill = fills[2 if i == 1 else i % 2]
            cell.border = border
            cell.alignment = align
            if i > 1 and headers[j] in formats:
                cell.number_format = formats[headers[j]]
            width = max(map(_width, str(value).split("\n")))
            widths[j] = min(48, max(widths[j], width + 5))
    for j, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(j)].width = width
    for i, row in enumerate(sheet, 1):
        lines = max(sum(max(1, ceil(_width(s) / (w - 4))) for s in str(c.value).split("\n"))
                    for c, w in zip(row, widths, strict=True))
        if lines > 19:
            raise ValueError(f"{i} 行目の長文を複数行に分割してください")
        sheet.row_dimensions[i].height = max(30, 20 * lines + 8)
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
    sheet.print_title_rows = "1:1"
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    sheet.sheet_view.showGridLines = False


def _stats(rows, index):
    count = 0
    amount = Decimal(0)
    for row in rows:
        count += 1
        if index is not None:
            value = row[index]
            if type(value) not in (int, float, Decimal):
                raise ValueError("合計対象は空欄のない数値列を指定してください")
            amount += Decimal(str(value))
    if not count:
        raise ValueError("明細がありません")
    return [count] if index is None else [count, amount]


def create(headers, rows, *, formats=None, total=None):
    if not headers or len(set(headers)) != len(headers) or not all(h.strip() for h in headers):
        raise ValueError("列名が空または重複しています")
    book = Workbook()
    sheet = book.active
    sheet.title = "明細"
    _write(sheet, headers, rows, formats or {})
    index = headers.index(total) if total is not None else None
    stats = _stats(sheet.iter_rows(min_row=2, values_only=True), index)
    labels = ["明細件数"] if index is None else ["明細件数", total]
    _write(book.create_sheet("集計"), labels, [stats], formats or {})
    return book


def save(book, path):
    buffer = BytesIO()
    book.save(buffer)
    saved = load_workbook(buffer, read_only=True)
    try:
        summary = list(saved["集計"].values)
        if len(summary) != 2 or len(summary[0]) not in (1, 2):
            raise ValueError("集計の構成が不正です")
        labels, stats = summary
        rows = iter(saved["明細"].values)
        headers = next(rows)
        index = headers.index(labels[1]) if len(labels) == 2 else None
        expected = _stats(rows, index)
        if expected != [Decimal(str(value)) for value in stats]:
            raise ValueError("明細と集計が一致しません")
    finally:
        saved.close()
    with Path(path).open("xb") as output:
        output.write(buffer.getbuffer())
