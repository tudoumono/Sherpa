"""領域の見出し行と見出しの階層を決め、値らしさを数える。"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from .. import evidence_ir
from . import core


def _data_like_count(values: list[str]) -> int:
    return sum(bool(core._ID_RE.fullmatch(value) or core._NUMBER_RE.fullmatch(value)) for value in values)


# 単位の付いた値（30秒・3回・10桁）。暦の語（年・月・日…）で始まる単位は見出しに多いので値に数えない。
_UNIT_VALUE_RE = re.compile(r"^[+-]?\d[\d,]*(?:\.\d+)?\s?(?![年月日週時期度曜号Qq四半])[A-Za-z%％ぁ-ゟ゠-ヿ一-鿿]{1,6}$")


def _is_value_like(value: str) -> bool:
    return bool(core._ID_RE.fullmatch(value) or core._NUMBER_RE.fullmatch(value) or _UNIT_VALUE_RE.fullmatch(value))


def _first_row_is_vertical_item_value(
    cells: list[evidence_ir.EvidenceElement], start_column: int, end_column: int, first_row: int,
) -> bool:
    """先頭行が、見出し無しの縦の項目・値の表（2 列・左列が項目名）の 1 行目かを返す。

    左列が全行とも値らしくない文字で、先頭行の右列だけが値（単位付きの値、または他の行の右列にも値がある数値・ID）
    のとき真。年のような数値は見出しになりうるため値に数えない。判断がつかなければ偽（見出し行のまま）。
    """
    by_row: dict[int, dict[int, str]] = defaultdict(dict)
    for cell in cells:
        row, column = core._row_column(cell)
        text = core._text(cell.value)
        if row is not None and column is not None and text and start_column <= column <= end_column:
            by_row[row][column] = text
    columns = {column for values in by_row.values() for column in values}
    if len(columns) != 2 or len(by_row) < 2 or first_row not in by_row:
        return False
    label_column, value_column = sorted(columns)
    if any(label_column not in values or _is_value_like(values[label_column]) for values in by_row.values()):
        return False
    first_value = by_row[first_row].get(value_column)
    if first_value is None or _YEAR_RE.fullmatch(first_value):
        return False
    if _UNIT_VALUE_RE.fullmatch(first_value):
        return True
    if not _is_value_like(first_value):
        return False
    return any(
        value_column in values and _is_value_like(values[value_column])
        for row, values in by_row.items() if row != first_row
    )


_DATA_NUMBER_RE = re.compile(r"^[+-]?[\d,]*\.?\d+%?$")
_YEAR_RE = re.compile(r"^(?:19|20)\d{2}$")


def _is_data_number(value: Any) -> bool:
    """見出しになりにくい数値（年度らしい 4 桁の整数を除く）。Evidence の値は文字列のこともあるため文字で判定する。"""
    if isinstance(value, bool):
        return False
    text = core._text(value)
    return bool(_DATA_NUMBER_RE.fullmatch(text)) and not _YEAR_RE.fullmatch(text)


def _is_header_band_row(row_cells: list[evidence_ir.EvidenceElement]) -> bool:
    texts = [core._text(cell.value) for cell in row_cells]
    if not texts:
        return False
    if any(_is_data_number(cell.value) for cell in row_cells):
        return False
    return not any(len(text) > 40 or text.endswith(("。", "！", "？")) or "\n" in text for text in texts)


def _text_cells_by_row(
    cells: list[evidence_ir.EvidenceElement], first_row: int, last_row: int,
) -> dict[int, list[evidence_ir.EvidenceElement]]:
    """`first_row`〜`last_row` の各行にある、文字のあるセル（元の並びのまま）。"""
    by_row: dict[int, list[evidence_ir.EvidenceElement]] = defaultdict(list)
    for cell in cells:
        row = core._row_column(cell)[0]
        if row is not None and first_row <= row <= last_row and core._text(cell.value):
            by_row[row].append(cell)
    return by_row


def _header_band_last_row(
    text_by_row: dict[int, list[evidence_ir.EvidenceElement]],
    start: int,
    chosen: int,
    end_column: int,
    start_column: int,
) -> int | None:
    """選んだ行までに数値を含むデータ行があれば、その直前までの連続した見出し行（文字・年度・日付だけの行）の最終行を返す。

    表題行の次から始まる複数段の見出しで、下段が疎なために本体の行が見出しに選ばれるのを避ける。
    該当しなければ None（選んだ行のまま）。
    """
    first_data = None
    for row in range(start, chosen + 1):
        row_cells = text_by_row.get(row, [])
        if any(_is_data_number(cell.value) for cell in row_cells):
            first_data = row
            break
    if first_data is None or first_data == start:
        return None
    for row in range(start, first_data):
        row_cells = text_by_row.get(row, [])
        if not _is_header_band_row(row_cells):
            return None
    last = first_data - 1
    last_cells = text_by_row.get(last, [])
    return last if len(last_cells) >= min(2, end_column - start_column + 1) else None


def _header_row(
    cells: list[evidence_ir.EvidenceElement],
    start_column: int,
    end_column: int,
    title_row: int | None,
    max_row: int,
) -> tuple[int | None, float]:
    min_row = min(row for cell in cells if (row := core._row_column(cell)[0]) is not None)
    start = (title_row + 1) if title_row is not None else min_row
    stop = min(max_row - 1, start + 4)
    text_by_row = _text_cells_by_row(cells, start, stop)
    last_text_row = max((core._row_column(cell)[0] or 0 for cell in cells if core._text(cell.value)), default=None)
    candidates: list[tuple[int, float, int]] = []
    for row in range(start, stop + 1):
        row_cells = text_by_row.get(row, [])
        if not row_cells:
            continue
        # 縦結合 label で文章を束ねる小表を header 表と誤認しない
        if any(core._span(cell, "row_span") > 1 for cell in row_cells):
            continue
        texts = [core._text(cell.value) for cell in row_cells]
        if any(len(text) > 40 or text.endswith(("。", "！", "？")) or "\n" in text for text in texts):
            continue
        if last_text_row is None or last_text_row <= row:      # これより下に文字のあるセルが無い
            continue
        nonempty = len(row_cells)
        width = end_column - start_column + 1
        if nonempty < min(2, width):
            continue
        string_ratio = sum(isinstance(cell.value, str) for cell in row_cells) / nonempty
        density = nonempty / width
        score = density * 0.75 + string_ratio * 0.25
        candidates.append((nonempty, score, -row))
    if not candidates:
        return None, 0.0
    nonempty, score, neg_row = max(candidates)
    band_last = _header_band_last_row(text_by_row, start, -neg_row, end_column, start_column)
    if band_last is not None:
        row_cells = text_by_row.get(band_last, [])
        width = end_column - start_column + 1
        nonempty = len(row_cells)
        string_ratio = sum(isinstance(cell.value, str) for cell in row_cells) / nonempty
        score = nonempty / width * 0.75 + string_ratio * 0.25
        neg_row = -band_last
    confidence = min(1.0, score * (1.0 if nonempty >= 2 else 0.7))
    if confidence < 0.55:
        return None, 0.0
    return -neg_row, round(confidence, 3)


def _header_text(cell: evidence_ir.EvidenceElement) -> str:
    """見出しセルの文字。日付・日時は、表示形式に従った文字（Excel の表示）を使う。"""
    typed = cell.extension.get("typed_value")
    if (isinstance(typed, dict) and typed.get("type") in {"date", "datetime", "time"}
            and cell.extension.get("display_status") in {"rendered", "supported"}):
        display = cell.extension.get("display_value")
        if isinstance(display, str) and display:
            return display
    return core._text(cell.value)


def _covering_values(
    cells: list[evidence_ir.EvidenceElement], rows: set[int],
) -> tuple[dict[int, list[evidence_ir.EvidenceElement]], dict[int, list[evidence_ir.EvidenceElement]]]:
    """`rows` の各行について、その行を覆う文字のあるセル（縦結合の続きを含む）と、その行から始まるセルを 1 回の走査で集める。"""
    first, last = min(rows), max(rows)
    covering: dict[int, list[evidence_ir.EvidenceElement]] = {row: [] for row in rows}
    starting: dict[int, list[evidence_ir.EvidenceElement]] = {row: [] for row in rows}
    for cell in cells:
        cell_row, cell_column = core._row_column(cell)
        if cell_row is None or cell_column is None:
            continue
        row_span = core._span(cell, "row_span")
        if cell_row > last or cell_row + row_span <= first:
            continue
        if cell_row in starting:
            starting[cell_row].append(cell)
        if not core._text(cell.value):
            continue
        for row in range(max(cell_row, first), min(cell_row + row_span, last + 1)):
            if row in covering:
                covering[row].append(cell)
    return covering, starting


def _covering_value(covering: list[evidence_ir.EvidenceElement], column: int) -> str | None:
    candidates = []
    for cell in covering:
        cell_column = core._row_column(cell)[1]
        if cell_column is not None and cell_column <= column < cell_column + core._span(cell, "column_span"):
            candidates.append((cell_column, _header_text(cell)))
    return min(candidates)[1] if candidates else None


def _header_paths(
    cells: list[evidence_ir.EvidenceElement],
    start_column: int,
    end_column: int,
    title_row: int | None,
    header_row: int,
) -> tuple[tuple[int, tuple[str, ...]], ...]:
    middle_rows = range(title_row + 1, header_row) if title_row is not None else range(0)
    covering, starting = _covering_values(cells, {*middle_rows, header_row})
    paths: list[tuple[int, tuple[str, ...]]] = []
    for column in range(start_column, end_column + 1):
        values: list[str] = []
        for row in middle_rows:
            value = _covering_value(covering[row], column)
            # 中間行は、複数列を束ねる見出しだけを header path にする
            if value:
                owner = next((cell for cell in starting[row]
                              if (core._row_column(cell)[1] or 0) <= column
                              < (core._row_column(cell)[1] or 0) + core._span(cell, "column_span")
                              and _header_text(cell) == value), None)
                if owner is not None and core._span(owner, "column_span") >= 2:
                    values.append(value)
        direct = _covering_value(covering[header_row], column)
        if direct:
            values.append(direct)
        paths.append((column, tuple(dict.fromkeys(values))))
    return tuple(paths)
