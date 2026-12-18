"""Excel の表示値・非表示の行列・結合範囲の読み取り。"""
from __future__ import annotations

import re
import zipfile

from . import base


_DISPLAY_MAX_CELLS = 300  # 表示値を返すセル数の上限（超えた分は `display_clipped` に件数）
_LAYOUT_LIST_MAX = 200  # 非表示の行・列／結合範囲を返す件数の上限
_LAYOUT_CHUNK_BYTES = 1 << 20  # シート XML を流し読みする 1 回の大きさ
_LAYOUT_TAG_RE = re.compile(rb"<(?:row|col|mergeCell)\b[^>]*>")
_CELL_TAG_RE = re.compile(rb"<c\b[^>]*>")
_XML_ATTR_RE = re.compile(rb'([A-Za-z:]+)="([^"]*)"')
_XML_TRUE = (b"1", b"true")
_TEXT_CELL_TYPES = (b"s", b"str", b"inlineStr", b"e", b"b")  # 文字・エラー・真偽のセルは数値の書式を当てない
_A1_COL_RE = re.compile(r"^[A-Z]+")


def _xlsx_sheet_layout(f, sheet_path: str, min_row: int, max_row: int, min_col: int, max_col: int,
                       budget: "base._TimeBudget") -> dict | None:
    """シート XML を流し読みして、窓（行 min_row..max_row・列 min_col..max_col）内の非表示の行・列、窓に掛かる結合範囲、窓内のセルの書式番号を返す。
    `{"rows": 行番号の昇順, "cols": 列番号の昇順, "merged": ["C2:E2", ...], "styles": {(行, 列): 書式番号}}`。読めない・時間内に終わらないときは None。
    """
    from openpyxl.utils import column_index_from_string
    from openpyxl.utils.cell import range_boundaries
    rows: set[int] = set()
    cols: set[int] = set()
    merged: list[str] = []
    styles: dict[tuple[int, int], int] = {}
    try:
        f.seek(0)
        with zipfile.ZipFile(f) as zf, zf.open(sheet_path.lstrip("/")) as fh:
            buf = b""
            row_no = 0
            while True:
                chunk = fh.read(_LAYOUT_CHUNK_BYTES)
                if not chunk:
                    break
                if budget.tick(every=1):
                    return None
                buf += chunk
                pos = 0
                for m in _LAYOUT_TAG_RE.finditer(buf):
                    tag = m.group(0)
                    if tag.startswith(b"<row"):
                        attrs = dict(_XML_ATTR_RE.findall(tag))
                        this_row = int(attrs[b"r"]) if b"r" in attrs else row_no + 1
                        in_window = min_row <= this_row <= max_row
                        body_end = -1
                        if in_window and not tag.endswith(b"/>"):
                            body_end = buf.find(b"</row>", m.end())
                            if body_end == -1:  # 行の途中でチャンクが切れた＝この行の頭から持ち越し、次のチャンクを足して読み直す
                                pos = m.start()
                                break
                        row_no = this_row
                        pos = m.end()
                        if attrs.get(b"hidden") in _XML_TRUE and in_window:
                            rows.add(row_no)
                        for cm in (_CELL_TAG_RE.finditer(buf, m.end(), body_end) if body_end != -1 else ()):
                            cattrs = dict(_XML_ATTR_RE.findall(cm.group(0)))
                            sid = int(cattrs.get(b"s", b"0") or 0)
                            ref = cattrs.get(b"r", b"").decode("ascii", "replace")
                            letters = _A1_COL_RE.match(ref)
                            if sid and cattrs.get(b"t") not in _TEXT_CELL_TYPES and letters:
                                col = column_index_from_string(letters.group(0))
                                if min_col <= col <= max_col:
                                    styles[(row_no, col)] = sid
                    elif tag.startswith(b"<col"):
                        pos = m.end()
                        attrs = dict(_XML_ATTR_RE.findall(tag))
                        if attrs.get(b"hidden") in _XML_TRUE:
                            lo, hi = int(attrs.get(b"min", 0)), int(attrs.get(b"max", 0))
                            cols.update(range(max(lo, min_col), min(hi, max_col) + 1))
                    else:
                        pos = m.end()
                        ref = dict(_XML_ATTR_RE.findall(tag)).get(b"ref", b"").decode("ascii", "replace")
                        c0, r0, c1, r1 = range_boundaries(ref)
                        if c0 <= max_col and c1 >= min_col and r0 <= max_row and r1 >= min_row:
                            merged.append(ref)
                cut = pos if pos < len(buf) and buf.startswith(b"<row", pos) else buf.rfind(b"<", pos)
                buf = buf[cut:] if cut != -1 else b""
    except Exception:
        return None
    return {"rows": sorted(rows), "cols": sorted(cols), "merged": merged, "styles": styles}


def _xlsx_style_formats(f) -> list[str] | None:
    """書式番号（セルの `s`）→ 表示形式コードの一覧（`xl/styles.xml` の cellXfs の並び）。読めなければ None。"""
    from xml.etree import ElementTree as ET
    from openpyxl.styles.numbers import BUILTIN_FORMATS
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    try:
        f.seek(0)
        with zipfile.ZipFile(f) as zf:
            root = ET.fromstring(zf.read("xl/styles.xml"))
    except Exception:
        return None
    custom = {int(n.get("numFmtId")): n.get("formatCode") or "General"
              for n in root.iter(f"{ns}numFmt") if n.get("numFmtId") is not None}
    xfs = root.find(f"{ns}cellXfs")
    if xfs is None:
        return None
    out = []
    for xf in xfs.findall(f"{ns}xf"):
        fid = int(xf.get("numFmtId") or 0)
        out.append(custom.get(fid) or BUILTIN_FORMATS.get(fid) or "General")
    return out


def _xlsx_display_cells(values: dict[tuple[int, int], object], styles: dict[tuple[int, int], int],
                        formats: list[str]) -> tuple[dict, dict]:
    """値と表示が違うセルの表示値を返す（`display`＝書式を当てた表示値・`display_format`＝当てられなかった書式コード。キーは A1 参照）。
    桁区切りだけの違い（182400→「182,400」）と General は載せない。`values` は数値・日付のセルだけ。
    """
    from openpyxl.utils import get_column_letter
    from ..ingest import excel_display
    shown: dict[str, str] = {}
    unrendered: dict[str, str] = {}
    for (r, c), v in sorted(values.items()):
        sid = styles.get((r, c))
        if not sid or sid >= len(formats):
            continue
        fmt = formats[sid]
        if fmt == "General":
            continue
        ref = f"{get_column_letter(c)}{r}"
        try:
            res = excel_display.format_display(v, fmt)
        except Exception:
            unrendered[ref] = fmt
            continue
        if res.status != "rendered" or res.value is None:
            unrendered[ref] = fmt
        elif res.value != str(v) and not _same_number(res.value, v):
            shown[ref] = res.value
    return shown, unrendered


def _same_number(shown: str, v) -> bool:
    """表示値（桁区切りを除く）が数値として値と同じか（書式が値の見え方を変えていないか）。"""
    if not isinstance(v, (int, float)):
        return False
    try:
        return float(shown.replace(",", "")) == float(v)
    except ValueError:
        return False


def _xlsx_range_extras(ws, formula_f, values: dict[tuple[int, int], object],
                       min_row: int, last_row: int, min_col: int, max_col: int) -> dict:
    """`xlsx_range` の結果へ足す付帯情報。値は変えない。`values` は窓内の数値・日付のセル（(行, 列)→値）。
    ① 非表示シート（`sheet_hidden`）② 窓内の非表示の行（`hidden_rows`）・列（`hidden_cols`）と結合範囲（`merged`）③ 表示値が値と違うセル（`display`／`display_format`）。
    ②③ が読めないときは `layout_check`／`display_check: "unavailable"`（無いことと取り違えさせない）。
    """
    from openpyxl.utils import get_column_letter
    out: dict = {}
    if getattr(ws, "sheet_state", "visible") != "visible":
        out["sheet_hidden"] = True
    if last_row < min_row:
        return out
    layout = None
    sheet_path = getattr(ws, "_worksheet_path", None)
    if formula_f is not None and sheet_path:
        layout = _xlsx_sheet_layout(formula_f, sheet_path, min_row, last_row, min_col, max_col, base._TimeBudget())
    if layout is None:
        out["layout_check"] = "unavailable"
    else:
        if layout["rows"]:
            out["hidden_rows"] = layout["rows"][:_LAYOUT_LIST_MAX]
        if layout["cols"]:
            out["hidden_cols"] = [get_column_letter(c) for c in layout["cols"][:_LAYOUT_LIST_MAX]]
        if layout["merged"]:
            out["merged"] = layout["merged"][:_LAYOUT_LIST_MAX]
    if values:
        formats = _xlsx_style_formats(formula_f) if (layout is not None and formula_f is not None) else None
        if formats is None:
            out["display_check"] = "unavailable"
        else:
            shown, unrendered = _xlsx_display_cells(values, layout["styles"], formats)
            items = [("display", k, v) for k, v in shown.items()] + [("display_format", k, v) for k, v in unrendered.items()]
            if len(items) > _DISPLAY_MAX_CELLS:
                out["display_clipped"] = len(items) - _DISPLAY_MAX_CELLS
            for key, k, v in items[:_DISPLAY_MAX_CELLS]:
                out.setdefault(key, {})[k] = v
    return out
