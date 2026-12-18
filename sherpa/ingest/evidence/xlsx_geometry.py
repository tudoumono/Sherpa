"""XLSX シートの列の幅・行の高さを読み、セルと図形のアンカーを同じ EMU の座標の矩形にする。
設計: docs/design/rag.md「取り込みのアーム」

列の幅の文字数 → EMU は、既定のフォント（styles の先頭の font）の数字 1 文字の幅による近似（`SheetMetrics.basis`）。
幅を表で持たないフォントは 7 px とみなす。アンカーのずれ（colOff・rowOff）はマーカーの列・行の幅で頭打ちにする。
非表示の行・列も元の大きさで数える（0 にしない）。非表示のセルにも重なりを残し、見えないことは行・列の非表示の理由で示す。
"""
from __future__ import annotations

import bisect
import math
import unicodedata
from xml.etree import ElementTree as ET

from .. import observation_vocab
from .base import _X, _XDR
from .drawing import _raw_xfrm

COORDINATE_SYSTEM = observation_vocab.COORDINATE_XLSX_SHEET_EMU

EMU_PER_PIXEL = 9525
EMU_PER_POINT = 12700
_MAX_DIGIT_WIDTH_PX = 7
# 既定のフォント（名前は NFKC・大きさ pt）→ 数字 1 文字の幅（px）。ここに無いフォントは `_MAX_DIGIT_WIDTH_PX`
_DIGIT_WIDTH_PX = {
    ("MS Pゴシック", 11.0): 8, ("MS PGothic", 11.0): 8,
    ("游ゴシック", 11.0): 8, ("Yu Gothic", 11.0): 8,
}
_DEFAULT_ROW_POINTS = 15.0
_MAX_COLUMNS = 16384
_MAX_ROWS = 1048576


def _float(value: str | None) -> float | None:
    try:
        number = float(value) if value is not None else None
    except ValueError:
        return None
    return number if number is not None and math.isfinite(number) else None


def digit_width(styles: ET.Element | None) -> int:
    """ブックの既定のフォント（`xl/styles.xml` の fonts の先頭）の数字 1 文字の幅（px）。"""
    font = styles.find(f"{_X}fonts/{_X}font") if styles is not None else None
    name = font.find(f"{_X}name") if font is not None else None
    size = font.find(f"{_X}sz") if font is not None else None
    if name is None or size is None:
        return _MAX_DIGIT_WIDTH_PX
    key = (unicodedata.normalize("NFKC", name.get("val") or ""), _float(size.get("val")))
    return _DIGIT_WIDTH_PX.get(key, _MAX_DIGIT_WIDTH_PX)


def _column_width_px(width: float, digit: int) -> int:
    """`<col width>`（文字数）を画素にする（数字 1 文字 `digit` px の近似）。"""
    return int(((256 * width + int(128 / digit)) / 256) * digit)


class _Axis:
    """行か列の 1 方向。既定の大きさと、大きさを指定した範囲（0 始まり・終わりは含まない）から境界の位置を出す。"""

    def __init__(self, default: int, ranges: list[tuple[int, int, int]], limit: int) -> None:
        self.default = default
        self.limit = limit
        self.starts: list[int] = []
        self.ends: list[int] = []
        self.deltas: list[int] = []
        self.cumulative = [0]
        last_end = 0
        for start, end, size in sorted(ranges):
            start = max(start, last_end)
            if end <= start:
                continue
            self.starts.append(start)
            self.ends.append(end)
            self.deltas.append(size - default)
            self.cumulative.append(self.cumulative[-1] + (size - default) * (end - start))
            last_end = end

    def edge(self, index: int) -> int:
        """`index` 番目（0 始まり）の行・列の手前の境界の位置（EMU）。"""
        index = max(0, index)
        i = bisect.bisect_left(self.starts, index)
        total = index * self.default + self.cumulative[i]
        if i and self.ends[i - 1] > index:
            total -= (self.ends[i - 1] - index) * self.deltas[i - 1]
        return total

    def index_at(self, position: float) -> int:
        """位置 `position`（EMU）を含む行・列（0 始まり）。範囲の外は端に寄せる。"""
        lo, hi = 0, self.limit - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.edge(mid) <= position:
                lo = mid
            else:
                hi = mid - 1
        return lo


class SheetMetrics:
    """1 シートの列の幅（`<cols>`・`sheetFormatPr`）と行の高さ（`<row ht>`）から、セルとアンカーの EMU の矩形を作る。"""

    def __init__(self, root: ET.Element | None, digit: int = _MAX_DIGIT_WIDTH_PX) -> None:
        self.basis = f"column_width_digit_{digit}px_approx"
        fmt = root.find(f"{_X}sheetFormatPr") if root is not None else None
        default_width = _float(fmt.get("defaultColWidth")) if fmt is not None else None
        base_width = (_float(fmt.get("baseColWidth")) if fmt is not None else None) or 8.0
        if default_width is not None and default_width > 0:
            default_column_px = _column_width_px(default_width, digit)
        else:
            default_column_px = math.ceil((max(base_width, 0.0) * digit + 5) / 8) * 8
        default_row_points = (_float(fmt.get("defaultRowHeight")) if fmt is not None else None) or _DEFAULT_ROW_POINTS
        default_column = default_column_px * EMU_PER_PIXEL
        default_row = round(default_row_points * EMU_PER_POINT)
        column_ranges: list[tuple[int, int, int]] = []
        for col in root.iter(f"{_X}col") if root is not None else ():
            low, high, width = _float(col.get("min")), _float(col.get("max")), _float(col.get("width"))
            if low is None or width is None or width <= 0:
                continue
            high = high if high is not None else low
            column_ranges.append(
                (int(low) - 1, min(int(high), _MAX_COLUMNS), _column_width_px(width, digit) * EMU_PER_PIXEL))
        row_ranges: list[tuple[int, int, int]] = []
        sheet_data = root.find(f"{_X}sheetData") if root is not None else None
        for row in sheet_data.iter(f"{_X}row") if sheet_data is not None else ():
            number, height = _float(row.get("r")), _float(row.get("ht"))
            if number is None or height is None or height <= 0:
                continue
            row_ranges.append((int(number) - 1, int(number), round(height * EMU_PER_POINT)))
        self.columns = _Axis(default_column, column_ranges, _MAX_COLUMNS)
        self.rows = _Axis(default_row, row_ranges, _MAX_ROWS)

    def cell_rect(self, row: int, column: int, row_span: int = 1, column_span: int = 1) -> list[int]:
        """セル（1 始まり・結合は範囲全体）の矩形 [x0, y0, x1, y1]。"""
        return [self.columns.edge(column - 1), self.rows.edge(row - 1),
                self.columns.edge(column - 1 + max(1, column_span)), self.rows.edge(row - 1 + max(1, row_span))]

    def range_rect(self, bounds: tuple[int, int, int, int]) -> list[int]:
        """セル範囲（min_col, min_row, max_col, max_row・1 始まり）の矩形。"""
        min_col, min_row, max_col, max_row = bounds
        return self.cell_rect(min_row, min_col, max_row - min_row + 1, max_col - min_col + 1)

    def cell_at(self, x: float, y: float) -> tuple[int, int]:
        """位置を含むセル（行・列・1 始まり）。"""
        return self.rows.index_at(y) + 1, self.columns.index_at(x) + 1

    def rows_between(self, y0: float, y1: float) -> tuple[int, int]:
        """縦の範囲 [y0, y1) にかかる行（1 始まり・両端を含む）。"""
        return self.rows.index_at(y0) + 1, self.rows.index_at(max(y0, y1 - 1)) + 1

    def covered_bounds(self, rect: list[int | float]) -> tuple[int, int, int, int]:
        """矩形にかかるセルの範囲（min_col, min_row, max_col, max_row・1 始まり）。"""
        x0, y0, x1, y1 = rect
        return (self.columns.index_at(x0) + 1, self.rows.index_at(y0) + 1,
                self.columns.index_at(max(x0, x1 - 1)) + 1, self.rows.index_at(max(y0, y1 - 1)) + 1)

    def anchor_rect(self, anchor: ET.Element) -> list[int] | None:
        """twoCellAnchor・oneCellAnchor（大きさは ext）・absoluteAnchor の矩形。読めなければ None。"""
        kind = anchor.tag.split("}")[-1]
        if kind == "absoluteAnchor":
            pos = anchor.find(f"{_XDR}pos")
            origin = (_float(pos.get("x")), _float(pos.get("y"))) if pos is not None else (None, None)
        else:
            start = _marker(anchor.find(f"{_XDR}from"))
            origin = self._marker_point(start) if start is not None else (None, None)
        if origin[0] is None or origin[1] is None:
            return None
        x0, y0 = int(origin[0]), int(origin[1])
        if kind == "twoCellAnchor":
            end = _marker(anchor.find(f"{_XDR}to"))
            if end is None:
                return None
            x1, y1 = self._marker_point(end)
        else:
            ext = anchor.find(f"{_XDR}ext")
            cx, cy = (_float(ext.get("cx")), _float(ext.get("cy"))) if ext is not None else (None, None)
            if cx is None or cy is None:
                return None
            x1, y1 = x0 + int(cx), y0 + int(cy)
        return [x0, y0, max(x0, x1), max(y0, y1)]

    def _marker_point(self, marker: tuple[int, int, int, int]) -> tuple[int, int]:
        """マーカー（列・行・ずれ）の位置。ずれはマーカーの列・行の幅で頭打ちにし、隣の列・行へ出さない。"""
        col, row, col_off, row_off = marker
        left, top = self.columns.edge(col), self.rows.edge(row)
        width, height = self.columns.edge(col + 1) - left, self.rows.edge(row + 1) - top
        return left + min(max(col_off, 0), width), top + min(max(row_off, 0), height)


def _marker(node: ET.Element | None) -> tuple[int, int, int, int] | None:
    if node is None:
        return None
    values = []
    for name in ("col", "row", "colOff", "rowOff"):
        child = node.find(f"{_XDR}{name}")
        number = _float(child.text) if child is not None else 0.0
        if number is None:
            return None
        values.append(int(number))
    return values[0], values[1], values[2], values[3]


def frame_transform(node: ET.Element, kind: str, rect: list[int]) -> tuple[float, float, float, float] | None:
    """アンカーの直下の図形の `xfrm`（off・ext）をアンカーの矩形へ写す変換 (sx, sy, tx, ty)。グループの子の位置に使う。"""
    raw = _raw_xfrm(node, kind, _XDR)
    if raw is None or not all(math.isfinite(value) for value in raw) or not raw[2] or not raw[3]:
        return None
    x, y, cx, cy = raw
    sx, sy = (rect[2] - rect[0]) / cx, (rect[3] - rect[1]) / cy
    return sx, sy, rect[0] - x * sx, rect[1] - y * sy
