"""Excel（openpyxl）のシート一覧と範囲の読み取り。"""
from __future__ import annotations

import io
import os
from typing import Callable

from .. import redact_keys
from . import base, failures, guard, xlsx_extras


# ---- Excel（openpyxl）----

def _reset_dims_keeping_record(ws) -> None:
    """`reset_dimensions` の前に、記録寸法を初回だけ worksheet に退避する（予算超過時の縮退に使う）。"""
    if not hasattr(ws, "_sherpa_rec_dims"):
        ws._sherpa_rec_dims = (ws.max_row, ws.max_column)
    ws.reset_dimensions()


def _ws_dims(ws, budget: "base._TimeBudget | None" = None) -> tuple[int, int]:
    """シートの実寸（行数・列数）。記録寸法（<dimension>）には頼らず実データを走査して数える（時間予算つき・超過は `_TimeOver`）。"""
    _reset_dims_keeping_record(ws)
    budget = budget or base._TimeBudget()  # 呼び出し全体で共有できる
    rows = 0
    cols = 0
    for row in ws.iter_rows(values_only=True):
        if budget.tick(every=1):  # 幅の広い行でも時間が掛かるため毎行判定
            raise base._TimeOver()
        rows += 1
        cols = max(cols, len(row))
    if budget.tick(every=1):
        raise base._TimeOver()
    return max(1, rows), max(1, cols)


_XLSX_MAX_ROWS = 1048576  # Excel の行・列の上限（これを超える範囲指定は拒否）
_XLSX_MAX_COLS = 16384



_CELL_MAX_CHARS = 32767  # Excel 自体の 1 セル上限（通常のセルは切らない）
_XLSX_TOTAL_CHARS_MAX = 2_000_000  # 1 回の返却で積む文字数の上限（超えたら行単位で打ち切り印を付ける）
_XLSX_CALL_MAX_ROWS = 5000  # max_rows として指定できる上限（実効の上限は積む文字数と応答のバイト）
_XLSX_CALL_MAX_COLS = 1000  # max_cols として指定できる上限
_FORMULA_NO_VALUE = "値なし（数式）"  # 数式セルで保存値（キャッシュ）が無いときの表示


def _cell_str(v, clean: Callable[[str], str] | None) -> str:
    if v is None:
        return ""
    s = str(v)
    if clean is not None:
        s = clean(s)  # 伏せ字→切り詰めの順
    return s[:_CELL_MAX_CHARS]


def _formula_cells_without_value(f, sheet: str, min_row: int, max_row: int, min_col: int, max_col: int,
                                 empty_pos: set[tuple[int, int]]) -> set[tuple[int, int]] | None:
    """`empty_pos`（保存値が空だったセルの (行, 列)）のうち、数式セルだったものの集合。数式側のブックを同じ範囲だけ読んで判定する。
    読めなければ None（呼び出し元は「数式の判定ができなかった」と申告する）。
    """
    try:
        import openpyxl
        f.seek(0)
        wb = openpyxl.load_workbook(f, read_only=True, data_only=False)
        ws = wb[sheet]
        found: set[tuple[int, int]] = set()
        budget = base._TimeBudget()
        for r, row in enumerate(ws.iter_rows(min_row=min_row, max_row=max_row, min_col=min_col, max_col=max_col,
                                              values_only=True), start=min_row):
            if budget.tick(every=1):
                return None
            for c, v in enumerate(row, start=min_col):
                if (r, c) in empty_pos and isinstance(v, str) and v.startswith("="):
                    found.add((r, c))
        return found
    except Exception:
        return None


def _load_workbook(f):
    import openpyxl
    f.seek(0)
    return openpyxl.load_workbook(f, read_only=True, data_only=True)


def _sheet_entry(entry: dict, ws) -> dict:
    """シート一覧の 1 件へ、非表示シートの印（`hidden: true`・「再表示」でも出せない very hidden は `very_hidden: true` も）を足す。"""
    state = getattr(ws, "sheet_state", "visible")
    if state != "visible":
        entry["hidden"] = True
        if state == "veryHidden":
            entry["very_hidden"] = True
    return entry


def xlsx_sheets(f) -> dict:
    """シート一覧と大きさ（`{"sheets": [{"name","max_row","max_col"}]}`・非表示シートは `hidden: true`）。開けなければ `{"error"}`。
    実寸の走査が時間予算を超えたシート以降は、シート名は返し、寸法は記録値（`dims_estimated: true`・記録が無ければ寸法キーを出さない）。
    `f` は呼び出し元が検証済みで開いたファイル（所有権はモジュール docstring 参照）。
    """
    err = guard._precheck_office(f)
    if err is not None:
        return err
    try:
        wb = base._cached_load(f, _load_workbook)
        out = []
        budget = base._TimeBudget()  # ブック全体で 1 つの予算
        over = False
        for ws in wb.worksheets:
            if not over:
                try:
                    r, c = _ws_dims(ws, budget)
                    out.append(_sheet_entry({"name": ws.title, "max_row": r, "max_col": c}, ws))
                    continue
                except base._TimeOver:
                    over = True
            # 予算超過: シート名は必ず返す。寸法は記録値＝推定（記録が無ければキーを出さない）
            rec_r, rec_c = getattr(ws, "_sherpa_rec_dims", (ws.max_row, ws.max_column))
            entry = {"name": ws.title, "dims_estimated": True}
            if rec_r:
                entry["max_row"] = rec_r
            if rec_c:
                entry["max_col"] = rec_c
            out.append(_sheet_entry(entry, ws))
        return {"sheets": out}
    except Exception as exc:
        return failures.result(exc)


class _PreadFile(io.RawIOBase):
    """fd を `os.pread` で読む読み取り専用ファイル。元の fd と読み位置を共有しない（複製した fd で読むと、キャッシュ中の元ファイルの読み位置が狂う）。"""

    def __init__(self, fd: int):
        super().__init__()
        self._fd = fd
        self._pos = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        data = os.pread(self._fd, len(b), self._pos)
        b[:len(data)] = data
        self._pos += len(data)
        return len(data)

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 1:
            offset += self._pos
        elif whence == 2:
            offset += os.fstat(self._fd).st_size
        self._pos = max(0, offset)
        return self._pos

    def tell(self) -> int:
        return self._pos

    def close(self) -> None:
        if not self.closed:
            os.close(self._fd)
        super().close()


def xlsx_range(f, sheet: str, range_a1: str | None = None,
              max_rows: int = 200, max_cols: int = 50,
              clean: Callable[[str], str] | None = None, budget_chars: int | None = None, *, diagram=None) -> dict:
    """`_xlsx_range` の入口。`budget_chars` は呼び出し側が返せる大きさの目安で、積んだ文字数がこれを超えた行で読むのをやめる（呼び出し側がどうせ切る分を読まない）。キャッシュ命中で `f` が閉じられても数式の判定に使えるよう、`f` の複製（別 fd）を用意して渡す。"""
    try:
        formula_f = io.BufferedReader(_PreadFile(os.dup(f.fileno())))
    except (OSError, ValueError):
        formula_f = None
    try:
        return _xlsx_range(f, formula_f, sheet, range_a1, max_rows, max_cols, clean, budget_chars, diagram)
    finally:
        if formula_f is not None:
            base._close_quiet(formula_f)


def xlsx_next_ranges(min_col: int, min_row: int, last_col: int, last_row: int, req_max_col: int, req_max_row: int) -> dict:
    """返した窓（列 min_col..last_col・行 min_row..last_row）の次を A1 で返す。
    `next_range`＝窓の下（要求の列幅いっぱい・行 last_row+1 から要求の末尾まで）、`next_cols_range`＝窓の右（窓と同じ行・列 last_col+1 から要求の末尾まで）。全部返したときは空。
    """
    from openpyxl.utils import get_column_letter
    out = {}
    if last_row < req_max_row:
        out["next_range"] = f"{get_column_letter(min_col)}{last_row + 1}:{get_column_letter(req_max_col)}{req_max_row}"
    if last_col < req_max_col:
        out["next_cols_range"] = f"{get_column_letter(last_col + 1)}{min_row}:{get_column_letter(req_max_col)}{last_row}"
    return out


def _clamp_call_size(max_rows, max_cols) -> tuple[int, int]:
    """1 回で返す行数・列数を 1〜`_XLSX_CALL_MAX_ROWS`／`_XLSX_CALL_MAX_COLS` に収める（読めない値は既定の 200・50）。"""
    try:
        max_rows = int(max_rows) if max_rows is not None else 200
    except (TypeError, ValueError):
        max_rows = 200
    max_rows = min(max(max_rows, 1), _XLSX_CALL_MAX_ROWS)  # 上限もクランプ
    try:
        max_cols = int(max_cols) if max_cols is not None else 50
    except (TypeError, ValueError):
        max_cols = 50
    max_cols = min(max(max_cols, 1), _XLSX_CALL_MAX_COLS)
    return max_rows, max_cols


def _requested_bounds(ws, range_a1: str | None, budget: "base._TimeBudget") -> tuple[int, int, int, int] | dict:
    """要求の範囲の (min_col, min_row, max_col, max_row)。`range_a1` 省略時はシートの実寸。不正・時間切れはエラーの dict。"""
    try:
        if range_a1:
            from openpyxl.utils.cell import range_boundaries
            min_col, min_row, max_col, max_row = range_boundaries(range_a1)
            if None in (min_col, min_row, max_col, max_row) or min(min_col, min_row, max_col, max_row) < 1:
                return {"error": "range が不正です"}
            if max_col < min_col:
                min_col, max_col = max_col, min_col  # 逆順（C3:A1）は A1:C3 に正規化して読む
            if max_row < min_row:
                min_row, max_row = max_row, min_row
        else:
            min_col, min_row = 1, 1
            max_row, max_col = _ws_dims(ws, budget)
    except base._TimeOver:
        return dict(base._TIME_ERROR)
    except Exception:
        return {"error": "range が不正です"}
    return min_col, min_row, max_col, max_row


def _scan_window(ws, cleaner, min_row: int, min_col: int, eff_max_row: int, eff_max_col: int,
                 budget: "base._TimeBudget", budget_chars: int | None) -> tuple | dict:
    """窓（行 min_row..eff_max_row・列 min_col..eff_max_col）のセルを文字列で積む。読めない・時間切れはエラーの dict。
    戻り値は (rows_out, empty_pos, num_values, clipped_cells, size_clipped, budget_stop, last_row)。
    """
    try:
        # 状態は原本の先頭行から選択範囲の終わりまで（行優先）辿って確定し、出力だけ要求範囲に絞る
        # （選択範囲より前で始まる鍵ブロックの漏れを防ぐ。時間は `_TimeBudget` で上限を掛ける）
        scan_from = 1 if cleaner is not None else min_row
        # 列も状態のためには 1 列目から行全体（実データの全列）を辿り、出力だけ列窓（min_col..eff_max_col）に切る（足りない列は空文字）
        scan_min_col = 1 if cleaner is not None else min_col
        scan_max_col = None if cleaner is not None else eff_max_col
        if cleaner is not None:
            _reset_dims_keeping_record(ws)  # max_col=None でも記録寸法に補完されないよう先に捨てる
        width = eff_max_col - min_col + 1
        rows_out = []
        empty_pos: set[tuple[int, int]] = set()
        num_values: dict[tuple[int, int], object] = {}
        clipped_cells = 0
        total_chars = 0
        clip_chars = 0  # 打ち切り判定用。空セルも JSON で 1 セル 4 バイト前後使うため len+4 で数える
        size_clipped = False
        budget_stop = False
        last_row = eff_max_row
        for row_no, row in enumerate(
            ws.iter_rows(min_row=scan_from, max_row=eff_max_row, min_col=scan_min_col, max_col=scan_max_col,
                        values_only=True),
            start=scan_from,
        ):
            if budget.tick(every=1):  # 幅の広い行は 1 行が重いため毎行判定
                return dict(base._TIME_ERROR)
            cells = [_cell_str(v, cleaner) for v in row]
            if row_no >= min_row:
                row_chars = sum(len(c) for c in cells[min_col - scan_min_col:min_col - scan_min_col + width])
                if rows_out and total_chars + row_chars > _XLSX_TOTAL_CHARS_MAX:  # この行を足すと上限超え＝この行以降を返さない
                    size_clipped = True
                    last_row = row_no - 1
                    break
                lo = min_col - scan_min_col
                win = cells[lo:lo + width]
                for ci, v in enumerate(row[lo:lo + width]):
                    if v is None:
                        empty_pos.add((row_no, min_col + ci))
                    elif len(str(v)) > _CELL_MAX_CHARS:
                        clipped_cells += 1
                    if v is not None and not isinstance(v, (str, bool)):
                        num_values[(row_no, min_col + ci)] = v
                total_chars += sum(len(c) for c in win)
                clip_chars += sum(len(c) + 4 for c in win) + 4 * (width - len(win))
                rows_out.append(win + [""] * (width - len(win)))
                if budget_chars and clip_chars > budget_chars and row_no < eff_max_row:
                    budget_stop = True
                    last_row = row_no
                    break
        if budget.tick(every=1):
            return dict(base._TIME_ERROR)
    except Exception:
        return {"error": "セル範囲の読み取りに失敗しました"}
    return rows_out, empty_pos, num_values, clipped_cells, size_clipped, budget_stop, last_row


def _xlsx_range(f, formula_f, sheet: str, range_a1: str | None, max_rows: int, max_cols: int,
                clean: Callable[[str], str] | None, budget_chars: int | None = None, diagram=None) -> dict:
    """セル範囲を表で返す（`range_a1` 省略時は先頭から `max_rows`×`max_cols`）。
    セル値は文字列化する（Excel の 1 セル上限 `_CELL_MAX_CHARS` を超える分だけ切り、`cells_clipped` に件数）。`clean` は切り詰める前に適用し、
    `KeyBlockRedactor(clean)` を行優先で 1 つ使い回す（鍵ブロックが複数セルにまたがっても伏せ続ける）。`max_rows`／`max_cols` は 1〜`_XLSX_CALL_MAX_ROWS`／`_XLSX_CALL_MAX_COLS` にクランプする。
    数式で保存値が無いセルは空にせず `_FORMULA_NO_VALUE` を返し（`formula_no_value` に件数）、判定できなければ `formula_check: "unavailable"`。
    積んだ文字数が `_XLSX_TOTAL_CHARS_MAX` を超えたら行単位で打ち切り `size_clipped: true`。
    返した範囲の非表示の行・列・結合範囲・表示値が値と違うセルは `_xlsx_range_extras` が付帯欄で足す（値は変えない）。逆順の範囲は正規化し、行・列が 0 の範囲は拒否する。
    上限を超えたら切り詰めて `truncated: true`（`range` は実際に返した範囲・続きは `next_range`＝下の行／`next_cols_range`＝右の列を A1 で返す）。`clean` がある場合、状態のため 1 行目から選択範囲の最終行まで
    （行全体）を辿り、選択外の行は出力に残さない。
    """
    err = guard._precheck_office(f)
    if err is not None:
        return err
    try:
        wb = base._cached_load(f, _load_workbook)
    except Exception as exc:
        return failures.result(exc)
    if sheet not in wb.sheetnames:
        return {"error": "シートが見つかりません"}
    ws = wb[sheet]
    max_rows, max_cols = _clamp_call_size(max_rows, max_cols)
    _range_budget = base._TimeBudget()  # 呼び出し全体（実寸算出＋走査）で 1 つの予算
    bounds = _requested_bounds(ws, range_a1, _range_budget)
    if isinstance(bounds, dict):
        return bounds
    min_col, min_row, max_col, max_row = bounds
    if diagram is not None:
        diagram.prepare_sheet(formula_f, ws)
        if not range_a1:
            max_col, max_row = diagram.dimensions(max_col, max_row, _XLSX_MAX_COLS, _XLSX_MAX_ROWS)
    if max_row > _XLSX_MAX_ROWS or max_col > _XLSX_MAX_COLS or min_row > _XLSX_MAX_ROWS or min_col > _XLSX_MAX_COLS:
        return {"error": "range が不正です（Excel の上限を超えています）"}  # 巨大な行番号で空行を延々と辿らせない
    req_rows = max_row - min_row + 1
    req_cols = max_col - min_col + 1
    truncated = req_rows > max_rows or req_cols > max_cols
    eff_max_row = min(max_row, min_row + max_rows - 1)
    eff_max_col = min(max_col, min_col + max_cols - 1)
    cleaner = redact_keys.KeyBlockRedactor(clean) if clean is not None else None
    scanned = _scan_window(ws, cleaner, min_row, min_col, eff_max_row, eff_max_col, _range_budget, budget_chars)
    if isinstance(scanned, dict):
        return scanned
    rows_out, empty_pos, num_values, clipped_cells, size_clipped, budget_stop, last_row = scanned
    formula_cells: set[tuple[int, int]] | None = set()
    if empty_pos:
        formula_cells = (_formula_cells_without_value(formula_f, sheet, min_row, last_row, min_col, eff_max_col, empty_pos)
                         if formula_f is not None else None)
        if formula_cells:
            for (r, c) in formula_cells:
                rows_out[r - min_row][c - min_col] = _FORMULA_NO_VALUE
    from openpyxl.utils import get_column_letter
    actual_range = f"{get_column_letter(min_col)}{min_row}:{get_column_letter(eff_max_col)}{last_row}"
    out = {"sheet": sheet, "range": actual_range, "rows": rows_out, "truncated": truncated or size_clipped or budget_stop}
    out.update(xlsx_next_ranges(min_col, min_row, eff_max_col, last_row, max_col, max_row))
    out.update(xlsx_extras._xlsx_range_extras(ws, formula_f, {k: v for k, v in num_values.items() if k[0] <= last_row},
                                  min_row, last_row, min_col, eff_max_col))
    if diagram is not None:
        diagram.sheet(formula_f, (min_col, min_row, eff_max_col, last_row), clean)
    if size_clipped:
        out["size_clipped"] = True
    if clipped_cells:
        out["cells_clipped"] = clipped_cells
    if formula_cells:
        out["formula_no_value"] = len(formula_cells)
    if formula_cells is None:
        out["formula_check"] = "unavailable"
    return out
