"""Excel の図形の文字を、重なるセル・行・表の範囲のどこに添えるかを Evidence の数（overlaps・placed_on）から決める。

元のセルの値は変えず、「重なっている」という事実だけを書く（廃止などの意味は機械が足さない）。
同じ文字をセルごとに繰り返さない: 1 セル主体はそのセル・1 行は行の先頭に 1 回・複数の行は各行に 1 回（文字は短く切る）と表の注記に全文 1 回・
表の外は表の注記に 1 回（表の行か列の並びの真横・真上・真下にあるものだけ。斜めの位置は図形自身の片の位置の行だけ）。
端が触れているだけのセル（`ATTACH_MIN_RATIO` 未満）には添えない。
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from . import evidence_ir, observation_vocab

# セルに対する割合・図形に対する割合のどちらかがこれ以上のセルにだけ図形の文字を添える（未満は端が触れているだけ）
ATTACH_MIN_RATIO = 0.25

COORDINATE_SYSTEM = observation_vocab.COORDINATE_XLSX_SHEET_EMU
_TEXT_TYPES = frozenset({"shape", "textbox"})
_QUOTE_MAX_CHARS = 80
# 表の行・セルに添える図形の文字の長さの上限（全文は表の注記と図形自身の片にある）
ROW_QUOTE_MAX_CHARS = 40
_SIDE_WORDS = {
    (observation_vocab.SIDE_ABOVE,): "上側", (observation_vocab.SIDE_BELOW,): "下側",
    (observation_vocab.SIDE_LEFT,): "左側", (observation_vocab.SIDE_RIGHT,): "右側",
    (observation_vocab.SIDE_ABOVE, observation_vocab.SIDE_LEFT): "左上",
    (observation_vocab.SIDE_ABOVE, observation_vocab.SIDE_RIGHT): "右上",
    (observation_vocab.SIDE_BELOW, observation_vocab.SIDE_LEFT): "左下",
    (observation_vocab.SIDE_BELOW, observation_vocab.SIDE_RIGHT): "右下",
}


@dataclass(frozen=True)
class RowLine:
    """表の 1 行に添える行（列の範囲つき）。"""

    shape_id: str
    first_column: int
    last_column: int
    line: str


@dataclass(frozen=True)
class ShapePlace:
    """図形 1 つの置き方の要約（人向け MD の注記に使う）。"""

    shape_id: str
    text: str
    range_text: str
    table_range: str
    table_relation: str
    side: str = ""
    nearest_cell: str = ""


@dataclass
class ShapeOverlays:
    """図形の文字の置き場所。セル ID・(表 ID, 行)・表 ID・図形 ID から引く（行は (図形 ID, 行) の組・`cell_table` はセル ID → 表 ID）。"""

    cell_lines: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    row_lines: dict[tuple[str, int], list[RowLine]] = field(default_factory=dict)
    table_notes: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    cell_table: dict[str, str] = field(default_factory=dict)
    places: dict[str, list[ShapePlace]] = field(default_factory=dict)

    def fronts(self) -> set[str]:
        return set(self.places)


def quoted(text: str) -> str:
    """注記に引用する図形の文字。長いものは先頭 `_QUOTE_MAX_CHARS` 字と元の字数にする（全文は図形自身の片にある）。"""
    if len(text) <= _QUOTE_MAX_CHARS:
        return text
    return f"{text[:_QUOTE_MAX_CHARS]}…（全{len(text)}字）"


def row_quoted(text: str) -> str:
    """表の行・セルに添える図形の文字。`ROW_QUOTE_MAX_CHARS` 字を超えたら切って「…」を付ける。"""
    return text if len(text) <= ROW_QUOTE_MAX_CHARS else text[:ROW_QUOTE_MAX_CHARS] + "…"


def column_letters(column: int) -> str:
    letters = ""
    while column > 0:
        column, rest = divmod(column - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def _columns_text(first: int, last: int) -> str:
    return column_letters(first) if first == last else f"{column_letters(first)}〜{column_letters(last)}"


def _range_text(first_column: int, first_row: int, last_column: int, last_row: int) -> str:
    first, last = f"{column_letters(first_column)}{first_row}", f"{column_letters(last_column)}{last_row}"
    return first if first == last else f"{first}:{last}"


def side_words(side: Iterable[str] | None) -> str:
    return _SIDE_WORDS.get(tuple(side or ()), "")


def _cell_box(cell: evidence_ir.EvidenceElement) -> tuple[int, int, int, int] | None:
    """セルの (行, 列, 終わりの行, 終わりの列)。結合セルは結合の範囲。"""
    extension = cell.locator.extension
    row, column = extension.get("row"), extension.get("column")
    if type(row) is not int or type(column) is not int:
        return None
    row_span, column_span = extension.get("row_span"), extension.get("column_span")
    row_span = row_span if type(row_span) is int and row_span > 0 else 1
    column_span = column_span if type(column_span) is int and column_span > 0 else 1
    return row, column, row + row_span - 1, column + column_span - 1


def placement_line(extension: dict) -> str | None:
    """placed_on 1 本を図形自身の片の行にする（範囲・表との関係・中心）。"""
    relation = extension.get("table_relation")
    table = extension.get("table_range") or ""
    covered = extension.get("covered_range") or ""
    if relation == observation_vocab.TABLE_INSIDE:
        where = f"表 {table} の中"
    elif relation == observation_vocab.TABLE_PARTIAL:
        where = f"表 {table} に一部かかる"
    elif relation == observation_vocab.TABLE_OUTSIDE:
        side = side_words(extension.get("side"))
        where = f"表 {table} の外" + (f"・{side}" if side else "") + f"・最寄りは {extension.get('nearest_cell')}"
    else:
        return None
    return observation_vocab.say("overlay_place", range=covered, where=where, center=extension.get("center_cell"))


def build(ir: evidence_ir.EvidenceIR) -> ShapeOverlays:
    """Evidence の overlaps（セルごとの割合）と placed_on（表との関係）から、図形の文字の置き場所を作る。xlsx 以外は空。"""
    out = ShapeOverlays()
    if ir.source.file_type != "xlsx":
        return out
    elements = {element.element_id: element for element in ir.elements}
    overlaps: dict[str, list[evidence_ir.EvidenceRelation]] = {}
    placed: dict[str, list[evidence_ir.EvidenceRelation]] = {}
    for relation in ir.relations:
        extension = relation.extension if isinstance(relation.extension, dict) else {}
        if extension.get("coordinate_system") != COORDINATE_SYSTEM:
            continue
        if relation.type == "overlaps":
            overlaps.setdefault(relation.source_id, []).append(relation)
        elif relation.type == observation_vocab.RELATION_PLACED_ON:
            placed.setdefault(relation.source_id, []).append(relation)
    for shape_id in dict.fromkeys([*overlaps, *placed]):
        shape = elements.get(shape_id)
        text = " ".join(str(shape.value or "").split()) if shape is not None else ""
        if shape is None or shape.type not in _TEXT_TYPES or not text:
            continue
        _place_shape(out, elements, shape_id, text, overlaps.get(shape_id, []), placed.get(shape_id, []))
    return out


def _place_shape(
    out: ShapeOverlays,
    elements: dict[str, evidence_ir.EvidenceElement],
    shape_id: str,
    text: str,
    overlaps: list[evidence_ir.EvidenceRelation],
    placed: list[evidence_ir.EvidenceRelation],
) -> None:
    """文字を持つ図形 1 つの置き場所を、添えるセルの表ごとに決める。添えるセルが無ければ表の注記（表の中・外）にする。"""
    short, text = row_quoted(text), quoted(text)
    by_table: dict[str, list[tuple[evidence_ir.EvidenceElement, tuple[int, int, int, int], float]]] = {}
    for relation in overlaps:
        cell = elements.get(relation.target_id)
        extension = relation.extension
        source_ratio = extension.get("source_overlap_ratio") or 0.0
        target_ratio = extension.get("target_overlap_ratio") or 0.0
        if cell is None or cell.type != "cell" or not cell.parent_id or max(source_ratio, target_ratio) < ATTACH_MIN_RATIO:
            continue
        box = _cell_box(cell)
        if box is not None:
            by_table.setdefault(cell.parent_id, []).append((cell, box, target_ratio))
    placed_by_table = {relation.target_id: relation.extension for relation in placed}
    for table_id, cells in by_table.items():
        first_row = min(box[0] for _, box, _ in cells)
        last_row = max(box[2] for _, box, _ in cells)
        first_column = min(box[1] for _, box, _ in cells)
        last_column = max(box[3] for _, box, _ in cells)
        range_text = _range_text(first_column, first_row, last_column, last_row)
        extension = placed_by_table.get(table_id, {})
        out.places.setdefault(shape_id, []).append(ShapePlace(
            shape_id, text, range_text, extension.get("table_range") or "",
            extension.get("table_relation") or observation_vocab.TABLE_INSIDE))
        if len(cells) == 1:
            cell, _box, ratio = cells[0]
            line = observation_vocab.say(
                "overlay_cell", value=short, cell=range_text, percent=round(ratio * 100))
            out.cell_lines.setdefault(cell.element_id, []).append((shape_id, line))
            out.cell_table[cell.element_id] = table_id
        elif first_row == last_row:
            line = observation_vocab.say(
                "overlay_row", value=short, row=first_row, columns=_columns_text(first_column, last_column))
            out.row_lines.setdefault((table_id, first_row), []).append(RowLine(shape_id, first_column, last_column, line))
        else:
            out.table_notes.setdefault(table_id, []).append(
                (shape_id, observation_vocab.say("overlay_range", value=text, range=range_text)))
            line = observation_vocab.say("overlay_range_row", value=short, range=range_text)
            for row in range(first_row, last_row + 1):
                out.row_lines.setdefault((table_id, row), []).append(RowLine(shape_id, first_column, last_column, line))
    if by_table:
        return
    for table_id, extension in placed_by_table.items():
        relation = extension.get("table_relation")
        if relation == observation_vocab.TABLE_OUTSIDE:
            if len(extension.get("side") or ()) != 1:
                continue
            line = observation_vocab.say(
                "overlay_outside", value=text, side=side_words(extension.get("side")), cell=extension.get("nearest_cell"))
        elif relation in (observation_vocab.TABLE_INSIDE, observation_vocab.TABLE_PARTIAL):
            line = observation_vocab.say("overlay_range", value=text, range=extension.get("covered_range"))
        else:
            continue
        out.table_notes.setdefault(table_id, []).append((shape_id, line))
        out.places.setdefault(shape_id, []).append(ShapePlace(
            shape_id, text, extension.get("covered_range") or "", extension.get("table_range") or "", relation,
            side_words(extension.get("side")), extension.get("nearest_cell") or ""))


def cell_extension_without_front_text(extension: dict, fronts: set[str]) -> dict:
    """セルの extension から、文字を添える図形の文字（`occluded_by.text`・`covered_by_text`）を外す（同じ文字を重ねて書かない）。"""
    occluded = extension.get("occluded_by")
    covered = extension.get("covered_by_text")
    drop_occluded = isinstance(occluded, dict) and occluded.get("element_id") in fronts and "text" in occluded
    drop_covered = isinstance(covered, dict) and covered.get("element_id") in fronts
    if not drop_occluded and not drop_covered:
        return extension
    out = dict(extension)
    if drop_occluded:
        out["occluded_by"] = {key: value for key, value in occluded.items() if key != "text"}
    if drop_covered:
        out.pop("covered_by_text")
    return out


def text_label(element: evidence_ir.EvidenceElement) -> str:
    """Excel の図形の文字を参照に添える言葉（「文字「…」・」）。文字の無い図形・Excel 以外は空。"""
    if not element.locator.sheet or element.type not in _TEXT_TYPES:
        return ""
    text = " ".join(str(element.value or "").split())
    return f"文字「{quoted(text)}」・" if text else ""


def human_line(place: ShapePlace, ref: str) -> str:
    """人向け MD の注記の文: 図形がセル・表のどこに重なるか（図形の文字は `ref` が持つ）。"""
    if place.table_relation == observation_vocab.TABLE_OUTSIDE:
        return observation_vocab.say("overlay_outside", human=True, ref=ref, table=place.table_range,
                                     side=place.side, cell=place.nearest_cell)
    subject = ("セル範囲 " if ":" in place.range_text else "セル ") + place.range_text
    return observation_vocab.say("overlay", human=True, subject=subject, ref=ref)
