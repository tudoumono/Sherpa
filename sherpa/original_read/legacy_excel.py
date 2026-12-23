"""旧 Excel の表示セルをシート順・行順に読む。数式は保存値のみ。"""
from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import time

_MAX_INPUT = 32 * 1024 * 1024
_MAX_OUTPUT = 16 * 1024 * 1024
_FORMAT, _PROTECTED, _MISSING, _LIMIT = 10, 11, 12, 13


def lines(f, deadline):
    """開いた原本を子プロセスで解析し、完読できた場合だけ返す。"""
    from . import failures

    if time.monotonic() >= deadline:
        raise TimeoutError
    f.seek(0)
    data = f.read(_MAX_INPUT + 1)
    if not data or len(data) > _MAX_INPUT:
        raise failures.ReadFailure("document_limit" if data else "document_format")
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", __file__], input=data,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=min(30, deadline - time.monotonic()),
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError from None
    except OSError:
        raise failures.ReadFailure("reader_failed") from None
    if result.returncode:
        raise failures.ReadFailure({_FORMAT: "document_format", _PROTECTED: "document_protected",
                           _MISSING: "reader_missing", _LIMIT: "document_limit"}.get(result.returncode, "reader_failed"))
    for line in io.BytesIO(result.stdout):
        if time.monotonic() >= deadline:
            raise TimeoutError
        yield line[:-1].decode("utf-8")


def _value(xlrd, book, cell):
    value = cell.value
    if cell.ctype == xlrd.XL_CELL_DATE:
        return xlrd.xldate_as_datetime(value, book.datemode).isoformat(" ")
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return "TRUE" if value else "FALSE"
    if cell.ctype == xlrd.XL_CELL_ERROR:
        return xlrd.error_text_from_code[value]
    if cell.ctype == xlrd.XL_CELL_NUMBER and value.is_integer():
        return str(int(value))
    return " ".join(str(value).splitlines())


def _visible_cells(xlrd, book, sheet, clean):
    name = " ".join(clean(sheet.name).splitlines())
    if not sheet.visibility:
        yield f"# {name}"
    for row in range(sheet.nrows):
        info = sheet.rowinfo_map.get(row)
        hidden = sheet.default_row_hidden if info is None else (
            info.hidden or (not info.has_default_height and info.height == 0))
        for col, cell in enumerate(sheet.row(row)):
            if cell.value == "":
                continue
            value = clean(str(cell.value)) if cell.ctype == xlrd.XL_CELL_TEXT else clean(_value(xlrd, book, cell))
            column = sheet.colinfo_map.get(col)
            if sheet.visibility or hidden or (column and (column.hidden or not column.width)):
                continue
            yield f"{name} {row + 1}行 {xlrd.cellname(row, col)}=" + " ".join(value.splitlines())


def _read(xlrd):
    if sys.platform.startswith("linux"):
        import resource

        limit = 512 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    from sherpa import redact_keys

    clean = redact_keys.KeyBlockRedactor(redact_keys.mask_orphan_key_body)
    remaining = _MAX_OUTPUT
    output = sys.stdout.buffer
    with open(os.devnull, "w") as log, contextlib.redirect_stdout(log), xlrd.open_workbook(
        file_contents=sys.stdin.buffer.read(), logfile=log,
        formatting_info=True, ragged_rows=True, on_demand=True,
    ) as book:
        for index in range(book.nsheets):
            sheet = book.sheet_by_index(index)
            for line in _visible_cells(xlrd, book, sheet, clean):
                data = (line + "\n").encode("utf-8")
                remaining -= len(data)
                if remaining < 0:
                    sys.exit(_LIMIT)
                output.write(data)
            if book.on_demand:
                book.unload_sheet(index)


if __name__ == "__main__":
    try:
        import xlrd
        try:
            _read(xlrd)
        except xlrd.XLRDError as exc:
            sys.exit(_PROTECTED if str(exc) == "Workbook is encrypted" else _FORMAT)
        except xlrd.compdoc.CompDocError:
            sys.exit(_FORMAT)
    except ImportError:
        sys.exit(_MISSING)
