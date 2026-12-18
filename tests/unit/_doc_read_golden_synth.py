"""文書の読み取りの出力の固定（`_doc_read_golden`）の合成のケース（Excel・zip の検査・ページ指定の純関数）。

開発用データで通らない経路を、原本をコードで作って通す。名前・文言は架空。Word・PowerPoint・PDF・先頭バイトは
`_doc_read_golden_docs` に置き、`SYNTHETIC` にまとめる。
"""
from __future__ import annotations

import datetime
import io
import random
import re
import struct
import warnings
import zipfile
from pathlib import Path
from typing import Callable

import openpyxl

import _doc_read_golden_docs as docs

BEGIN = "-----BEGIN RSA PRIVATE KEY-----"
END = "-----END RSA PRIVATE KEY-----"


# ---- 作成補助 ----

def _xlsx_with_cells(path: Path, cells: dict[str, object], title: str = "Sheet1") -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = title
    for ref, value in cells.items():
        ws[ref] = value
    wb.save(path)
    return path


def _grid_xlsx(path: Path, rows: int, cols: int, title: str = "表") -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = title
    for r in range(1, rows + 1):
        for c in range(1, cols + 1):
            ws.cell(row=r, column=c, value=f"r{r}c{c}")
    wb.save(path)
    return path


def rezip(src: Path, dst: Path, edits: dict[str, object] | None = None, *, method: int = zipfile.ZIP_DEFLATED) -> Path:
    """zip の中身を写す。`edits` の名前は差し替える（bytes・bytes を返す関数・None なら消す）。"""
    edits = edits or {}
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w", method) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename in edits:
                edit = edits[item.filename]
                if edit is None:
                    continue
                data = edit(data) if callable(edit) else edit
            zout.writestr(item.filename, data)
    return dst


def find_cd(raw: bytearray, member: str) -> int:
    """central directory の `member` のレコードの位置。"""
    name_b = member.encode()
    idx = 0
    while True:
        idx = raw.find(b"PK\x01\x02", idx)
        if idx == -1:
            raise LookupError(member)
        name_len = struct.unpack_from("<H", raw, idx + 28)[0]
        if bytes(raw[idx + 46:idx + 46 + name_len]) == name_b:
            return idx
        idx += 4


def patch_cd(path: Path, member: str, **fields: int) -> Path:
    """central directory の欄（`crc`・`compress_size`・`file_size`・`flags`・`method`）だけを書き換える（実データは無改変）。"""
    offsets = {"flags": (8, "<H"), "method": (10, "<H"), "crc": (16, "<I"), "compress_size": (20, "<I"),
               "file_size": (24, "<I")}
    raw = bytearray(path.read_bytes())
    idx = find_cd(raw, member)
    for name, value in fields.items():
        offset, fmt = offsets[name]
        struct.pack_into(fmt, raw, idx + offset, value)
    path.write_bytes(bytes(raw))
    return path


def _duplicate_cd_entry(path: Path, member: str, new_name: str) -> Path:
    """`member` の central directory レコードを同じ header_offset のまま `new_name`（同じ長さ）で複製する。"""
    raw = bytearray(path.read_bytes())
    start = find_cd(raw, member)
    name_len, extra_len, comment_len = struct.unpack_from("<HHH", raw, start + 28)
    rec_len = 46 + name_len + extra_len + comment_len
    record = bytearray(raw[start:start + rec_len])
    record[46:46 + name_len] = new_name.encode()
    eocd = raw.rfind(b"PK\x05\x06")
    cd_size = struct.unpack_from("<I", raw, eocd + 12)[0]
    n_disk, n_total = struct.unpack_from("<HH", raw, eocd + 8)
    new_raw = raw[:start + rec_len] + record + raw[start + rec_len:]
    e = eocd + len(record)
    struct.pack_into("<HH", new_raw, e + 8, n_disk + 1, n_total + 1)
    struct.pack_into("<I", new_raw, e + 12, cd_size + len(record))
    path.write_bytes(bytes(new_raw))
    return path


def _set_encrypted_flag(path: Path, member: str) -> Path:
    """central directory と local header の両方の暗号化の印を立てる。"""
    raw = bytearray(path.read_bytes())
    cd = find_cd(raw, member)
    struct.pack_into("<H", raw, cd + 8, struct.unpack_from("<H", raw, cd + 8)[0] | 1)
    local = struct.unpack_from("<I", raw, cd + 42)[0]
    struct.pack_into("<H", raw, local + 6, struct.unpack_from("<H", raw, local + 6)[0] | 1)
    path.write_bytes(bytes(raw))
    return path


def _layout_xlsx(path: Path) -> Path:
    """非表示の行・列・シート、結合、表示形式（描ける・描けない・桁区切りだけ）を持つブック。"""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "予算"
    ws["A1"] = "見出し"
    ws.merge_cells("A1:C1")
    ws["A2"], ws["B2"], ws["C2"], ws["D2"] = "率", 0.125, 182400, 5
    ws["B2"].number_format = "0.0%"
    ws["C2"].number_format = "#,##0"
    ws["D2"].number_format = '"a)"0'
    ws["A3"], ws["B3"], ws["C3"], ws["D3"] = "日", datetime.datetime(2019, 7, 1), 3, -4
    ws["B3"].number_format = "yyyy/m/d"
    ws["C3"].number_format = "0.00"
    ws["D3"].number_format = "0;[赤]-0"
    ws["A4"], ws["B4"], ws["C4"] = "非表示行", 940, True
    ws["C4"].number_format = "0.0"
    ws.row_dimensions[4].hidden = True
    ws.column_dimensions["E"].hidden = True
    ws.column_dimensions["G"].hidden = True
    ws["E1"], ws["F5"] = "メモ", "右下"
    ws.merge_cells("D5:F6")
    wb.create_sheet("前年度").sheet_state = "hidden"
    wb.create_sheet("控え").sheet_state = "veryHidden"
    wb["前年度"]["A1"] = 0.5
    wb["前年度"]["A1"].number_format = "0%"
    wb.save(path)
    return path


# ---- Excel ----

def _xlsx_layout(run) -> None:
    """非表示・結合・表示形式の付帯欄、キャッシュに当たる 2 回目、シート XML を小さな塊で読む場合。"""
    dr = run.dr
    p = _layout_xlsx(run.path("l.xlsx"))
    run.call("sheets", dr.xlsx_sheets, run.open(p))
    run.call("range", dr.xlsx_range, run.open(p), "予算", "A1:G6")
    run.call("range-hit", dr.xlsx_range, run.open(p), "予算", "A1:G6")
    run.call("range+clean", dr.xlsx_range, run.open(p), "予算", "A1:G6", clean=run.clean)
    run.call("right", dr.xlsx_range, run.open(p), "予算", "C2:F5")
    run.call("default", dr.xlsx_range, run.open(p), "予算")
    run.call("hidden-sheet", dr.xlsx_range, run.open(p), "前年度")
    run.call("very-hidden", dr.xlsx_range, run.open(p), "控え")
    for chunk in (97, 7):
        run.clear_cache()
        with run.patched("_LAYOUT_CHUNK_BYTES", chunk):
            run.call(f"chunk{chunk}", dr.xlsx_range, run.open(p), "予算", "A1:G6")
    wb = openpyxl.Workbook()
    for r in range(1, 311):
        wb.active.cell(r, 1, r / 400).number_format = "0.0%"
        wb.active.cell(r, 2, r).number_format = "0;-0"
    wb.save(run.path("pct.xlsx"))
    run.call("display-many", dr.xlsx_range, run.open(run.path("pct.xlsx")), "Sheet", max_rows=400)


def _xlsx_cells(run) -> None:
    """セルの切り詰め（上限ちょうど・1 字超え・伏せ字で長さが変わる）、保存値の無い数式、読む大きさの引数。"""
    dr = run.dr
    limit = 32767
    long_values = {b"@long-y@": b"y" * (limit + 1), b"@long-secret@": b"SECRET" + b"z" * (limit - 3),
                   b"@long-digits@": b"0123456" + b"w" * (limit - 6)}
    short = _xlsx_with_cells(run.path("short.xlsx"), {
        "A1": "x" * limit, "B1": "@long-y@", "C1": "@long-secret@", "D1": "@long-digits@",
        "A2": "=1+1", "B2": 7, "C2": "=A2*2", "E2": "末尾", "A3": "SECRET_KEY=abc", "B3": 1234567, "C3": False})

    def lengthen(data: bytes) -> bytes:
        for marker, value in long_values.items():
            data = data.replace(marker, value)
        return data

    p = rezip(short, run.path("c.xlsx"), {"xl/worksheets/sheet1.xml": lengthen})
    run.call("cells", dr.xlsx_range, run.open(p), "Sheet1")
    run.call("cells+clean", dr.xlsx_range, run.open(p), "Sheet1", clean=run.clean)
    run.call("cells-hit", dr.xlsx_range, run.open(p), "Sheet1", "A2:E3")
    for label, rows, cols in (("zero", 0, 0), ("text", "x", "y"), ("none", None, None), ("huge", 10 ** 9, 10 ** 9),
                              ("one", 1, 1)):
        run.call(f"size-{label}", dr.xlsx_range, run.open(p), "Sheet1", "A2:E3", max_rows=rows, max_cols=cols)
    g = _grid_xlsx(run.path("g.xlsx"), 30, 8)
    for budget in (1, 40, 200, 10 ** 6):
        run.call(f"budget{budget}", dr.xlsx_range, run.open(g), "表", budget_chars=budget)
        run.call(f"budget{budget}+clean", dr.xlsx_range, run.open(g), "表", "B3:H30", budget_chars=budget,
                 clean=run.clean)
    run.call("grid-small", dr.xlsx_range, run.open(g), "表", "B2:H30", max_rows=4, max_cols=3)
    wb = openpyxl.Workbook()
    for r in range(1, 71):
        wb.active.cell(r, 1, "大" * 32000)
        wb.active.cell(r, 2, r)
    wb.save(run.path("big.xlsx"))
    run.call("size-clip", dr.xlsx_range, run.open(run.path("big.xlsx")), "Sheet", max_rows=100)
    run.call("size-clip-window", dr.xlsx_range, run.open(run.path("big.xlsx")), "Sheet", "B1:B70", max_rows=100)


def _xlsx_keys(run) -> None:
    """鍵ブロックがセル・行・窓の外の列や行にまたがるときの伏せ字。"""
    dr = run.dr
    p = _xlsx_with_cells(run.path("k.xlsx"), {
        "A1": "x" * 190 + BEGIN, "B1": "鍵の途中", "A2": "A" * 300, "C2": "token=SECRET9", "A3": END + " 後ろ",
        "B4": BEGIN, "D4": "MIIEowIBAAKCAQEAsecretbody", "E4": END, "A6": "ふつうの文"}, title="鍵")
    for label, window in (("all", "A1:E6"), ("sub", "A2:A3"), ("right", "D4:D4"), ("below", "A5:E6"), ("col", "C1:C6")):
        run.call(label, dr.xlsx_range, run.open(p), "鍵", window, clean=run.clean)
    run.call("plain", dr.xlsx_range, run.open(p), "鍵", "A1:E6")
    run.call("default+clean", dr.xlsx_range, run.open(p), "鍵", clean=run.clean)


def _xlsx_dims(run) -> None:
    """寸法の記録（<dimension>）が無い・小さいブック、時間切れで記録の寸法へ縮退する一覧。"""
    dr = run.dr
    p = _xlsx_with_cells(run.path("d.xlsx"), {"AD3": BEGIN, "B5": "MIIEpAIBAAKCAQEAsecretbody", "AD9": END, "A20": "tail"},
                         title="S")
    nodim = rezip(p, run.path("nodim.xlsx"), {"xl/worksheets/sheet1.xml": lambda d: re.sub(rb"<dimension[^>]*/>", b"", d)})
    small = rezip(p, run.path("small.xlsx"), {"xl/worksheets/sheet1.xml": lambda d: re.sub(
        rb"<dimension[^>]*/>", b'<dimension ref="A1:B20"/>', d)})
    for tag, path in (("nodim", nodim), ("small", small)):
        run.clear_cache()
        run.call(f"{tag}-sheets", dr.xlsx_sheets, run.open(path))
        run.call(f"{tag}-default", dr.xlsx_range, run.open(path), "S")
        run.call(f"{tag}-default+clean", dr.xlsx_range, run.open(path), "S", clean=run.clean)
        run.call(f"{tag}-window+clean", dr.xlsx_range, run.open(path), "S", "A1:B20", clean=run.clean)
        with run.fail_at(1):
            run.call(f"{tag}-sheets-over", dr.xlsx_sheets, run.open(path))
    wb = openpyxl.Workbook()
    for k in range(3):
        ws = wb.active if k == 0 else wb.create_sheet(f"S{k}")
        for _ in range(4 + k):
            ws.append(["x"] * (3 + k))
    wb.save(run.path("three.xlsx"))
    three = run.path("three.xlsx")
    for k in (1, 4, 6, 8, 99):
        run.clear_cache()
        with run.fail_at(k):
            run.call(f"three-over{k}", dr.xlsx_sheets, run.open(three))
    run.clear_cache()
    run.call("three-range-first", dr.xlsx_range, run.open(three), "S1", "A1:B2")
    with run.fail_at(1):
        run.call("three-after-range-over", dr.xlsx_sheets, run.open(three))
    run.call("three-sheets", dr.xlsx_sheets, run.open(three))


def _xlsx_errors(run) -> None:
    """開けない・範囲が不正・シートが無い・シート XML や書式の XML が壊れているブック。"""
    dr = run.dr
    base = _xlsx_with_cells(run.path("e.xlsx"), {"A1": 0.5, "B1": "x", "C1": "y", "A3": "下"}, title="S")
    ws_name = "xl/worksheets/sheet1.xml"
    for label, window in (("unknown-sheet", None), ("not-range", "not-a-range"), ("column", "A:A"), ("row", "2:3"),
                          ("zero", "A0:B2"), ("beyond", "A1048577:A1048578"), ("wide", "XFE1:XFE2")):
        run.call(label, dr.xlsx_range, run.open(base), "無い" if label == "unknown-sheet" else "S", window)
    broken = run.path("broken.xlsx")
    broken.write_bytes(b"not an office zip")
    other = run.path("other.xlsx")
    with zipfile.ZipFile(other, "w") as zf:
        zf.writestr("readme.txt", "架空の zip")
    for label, path in (("broken", broken), ("not-xlsx", other)):
        run.call(f"{label}-sheets", dr.xlsx_sheets, run.open(path))
        run.call(f"{label}-range", dr.xlsx_range, run.open(path), "S")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for label, edits in (
            ("bad-xml", {ws_name: lambda d: d[:len(d) // 2]}),
            ("bad-merge", {ws_name: lambda d: d.replace(b"</sheetData>", b'</sheetData><mergeCells count="1">'
                                                                         b'<mergeCell ref="A"/></mergeCells>')}),
            ("no-styles", {"xl/styles.xml": None}),
            ("no-xfs", {"xl/styles.xml": lambda d: re.sub(rb"<cellXfs.*?</cellXfs>", b"", d, flags=re.S)}),
        ):
            run.clear_cache()
            path = rezip(base, run.path(f"{label}.xlsx"), edits)
            run.call(f"{label}-window", dr.xlsx_range, run.open(path), "S", "A1:C1")
            run.call(f"{label}-sheets", dr.xlsx_sheets, run.open(path))


def _xlsx_bytesio(run) -> None:
    """`fileno` の無い入力（実ファイルでない）: 寸法・キャッシュ・数式と付帯欄の判定ができない経路。"""
    dr = run.dr
    p = _layout_xlsx(run.path("l.xlsx"))
    data = p.read_bytes()
    run.call("sheets", dr.xlsx_sheets, io.BytesIO(data))
    run.call("range", dr.xlsx_range, io.BytesIO(data), "予算", "A1:E4")
    f = _xlsx_with_cells(run.path("f.xlsx"), {"A1": "=1+1", "B1": 3, "C1": "x"}, title="S")
    run.call("formula", dr.xlsx_range, io.BytesIO(f.read_bytes()), "S")
    run.call("formula-file", dr.xlsx_range, run.open(f), "S")
    run.call("formula-file-hit", dr.xlsx_range, run.open(f), "S")
    run.call("head", dr.file_head, io.BytesIO(data))


def _xlsx_time(run) -> None:
    """Excel の時間切れ（確かめの点の k 回目）と、呼び出し元の期限切れ。"""
    dr = run.dr
    p = _xlsx_with_cells(run.path("t.xlsx"), {"A1": "=1+1", "B1": 0.25, "A3": "x", "B4": 0.5, "C5": "末尾"}, title="S")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for k in (1, 2, 3, 5, 6, 7, 8, 9, 12, 14):
            for label, args, kwargs in (("window", ("A1:C5",), {}), ("default", (), {}),
                                        ("clean", ("B2:C5",), {"clean": run.clean})):
                run.clear_cache()
                with run.fail_at(k):
                    run.call(f"{label}-over{k}", dr.xlsx_range, run.open(p), "S", *args, **kwargs)
    with run.expired_deadline():
        run.call("deadline-sheets", dr.xlsx_sheets, run.open(p))
        run.call("deadline-window", dr.xlsx_range, run.open(p), "S", "A1:C5")
        run.call("deadline-default", dr.xlsx_range, run.open(p), "S")
    with run.real_budget(), run.env(SHERPA_DOC_READ_MAX_SECONDS="x"):
        run.call("seconds-invalid", dr.xlsx_range, run.open(p), "S", "A1:C5")
    with run.real_budget(), run.env(SHERPA_DOC_READ_MAX_SECONDS="-1"):
        run.call("seconds-negative", dr.xlsx_sheets, run.open(p))


def _xlsx_cache(run) -> None:
    """キャッシュの件数の上限での追い出しと、大きな入力をキャッシュしない経路（どちらも戻り値は変わらない）。"""
    dr = run.dr
    paths = [_grid_xlsx(run.path(f"c{i}.xlsx"), 2, 2) for i in range(10)]
    for i, path in enumerate(paths):
        run.call(f"load{i}", dr.xlsx_range, run.open(path), "表")
    run.call("evicted-again", dr.xlsx_range, run.open(paths[0]), "表", clean=run.clean)
    big = run.path("big.xlsx")
    rezip(paths[1], big)
    with zipfile.ZipFile(big, "a", zipfile.ZIP_STORED) as zf:
        zf.writestr("xl/media/blob.bin", random.Random(7).randbytes(9 * 1024 * 1024))
    for i in range(2):
        run.call(f"big{i}", dr.xlsx_range, run.open(big), "表")
    run.call("big-sheets", dr.xlsx_sheets, run.open(big))


# ---- zip の検査 ----

def _zip_member(path: Path, member: str, data: bytes, method: int = zipfile.ZIP_DEFLATED) -> Path:
    with zipfile.ZipFile(path, "w", method) as zf:
        zf.writestr(member, data)
    return path


def _zip_guards(run) -> None:
    """展開サイズの見積もりと実測・件数・重なり・圧縮方式・壊れた圧縮データ・暗号化・名前の読めない zip・ファイルの大きさ。"""
    dr = run.dr
    sheet = "xl/worksheets/sheet1.xml"
    cases: list[tuple[str, Callable[[], Path]]] = []
    p = run.path
    cases.append(("many", lambda: _many_entries(p("many.xlsx"), 10_001)))
    cases.append(("huge-declared", lambda: patch_cd(_zip_member(p("h.xlsx"), sheet, b"x" * 100), sheet,
                                                     file_size=200 * 1024 * 1024)))
    cases.append(("spoof-small", lambda: patch_cd(_zip_member(p("s.xlsx"), sheet, b"x" * (2 * 1024 * 1024)), sheet,
                                                   file_size=500)))
    cases.append(("duplicate", lambda: _duplicate_cd_entry(_zip_member(p("dup.xlsx"), "a.xml", b"hello" * 100),
                                                           "a.xml", "b.xml")))
    cases.append(("bzip2", lambda: _zip_member(p("bz.xlsx"), sheet, b"<worksheet/>", zipfile.ZIP_BZIP2)))
    cases.append(("bad-local", lambda: _bad_local_header(_zip_member(p("bl.xlsx"), sheet, b"<worksheet/>"))))
    cases.append(("past-end", lambda: patch_cd(_zip_member(p("pe.xlsx"), sheet, b"<w/>" * 10, zipfile.ZIP_STORED), sheet,
                                               compress_size=1 << 20, file_size=1 << 20)))
    cases.append(("short", lambda: _short_deflate(p("sh.xlsx"), sheet)))
    cases.append(("bad-deflate", lambda: _bad_deflate(p("bd.xlsx"), sheet)))
    cases.append(("encrypted", lambda: _set_encrypted_flag(_zip_member(p("en.xlsx"), "api_key=SECRET", b"x"),
                                                            "api_key=SECRET")))
    cases.append(("bad-name", lambda: _bad_utf8_name(_zip_member(p("bn.xlsx"), "a.xml", b"x"))))
    for label, make in cases:
        path = make()
        run.call(label, dr.xlsx_sheets, run.open(path))
    run.call("close-fails", dr.xlsx_sheets, _CloseFails(_many_entries(p("m2.xlsx"), 10_001).read_bytes()))
    good = _grid_xlsx(p("good.xlsx"), 3, 3)
    with run.env(SHERPA_DOC_READ_MAX_UNZIP_BYTES="4096"):
        run.call("unzip-env-small", dr.xlsx_sheets, run.open(good))
        crc = patch_cd(_zip_member(p("crc.xlsx"), sheet, b"<w>" + b" " * 40_000), sheet, file_size=100)
        run.call("unzip-actual-over", dr.xlsx_sheets, run.open(crc))
    for value in ("x", "0", "-5"):
        with run.env(SHERPA_DOC_READ_MAX_UNZIP_BYTES=value, SHERPA_DOC_READ_MAX_BYTES=value):
            run.call(f"env-invalid{value}", dr.xlsx_range, run.open(good), "表")
    with run.env(SHERPA_DOC_READ_MAX_BYTES="10"):
        run.call("size-sheets", dr.xlsx_sheets, run.open(good))
        run.call("size-range", dr.xlsx_range, run.open(good), "表")
        run.call("size-docx", dr.docx_paragraphs, run.open(good))
        run.call("size-pptx", dr.pptx_slides, run.open(good))
    spoof_docx = patch_cd(_zip_member(p("sd.docx"), "word/document.xml", b"x" * (2 * 1024 * 1024)),
                          "word/document.xml", file_size=500)
    run.call("spoof-docx", dr.docx_paragraphs, run.open(spoof_docx))
    run.call("spoof-pptx", dr.pptx_slides, run.open(spoof_docx))
    run.call("spoof-range", dr.xlsx_range, run.open(spoof_docx), "S")


class _CloseFails(io.BytesIO):
    """閉じると失敗する入力。"""

    def close(self):
        if not getattr(self, "_failed", False):
            self._failed = True
            raise OSError("閉じられない")
        super().close()


def _many_entries(path: Path, count: int) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        for k in range(count):
            zf.writestr(f"p{k}.xml", b"")
    return path


def _bad_local_header(path: Path) -> Path:
    raw = bytearray(path.read_bytes())
    raw[0:4] = b"PK\x09\x09"
    path.write_bytes(bytes(raw))
    return path


def _short_deflate(path: Path, member: str) -> Path:
    """圧縮データの長さだけを短く偽った zip（読み切っても圧縮データの終わりに達しない）。"""
    _zip_member(path, member, bytes(random.Random(3).randbytes(4000)))
    with zipfile.ZipFile(path) as zf:
        size = zf.getinfo(member).compress_size
    return patch_cd(path, member, compress_size=size - 50)


def _bad_deflate(path: Path, member: str) -> Path:
    """圧縮データの中身を壊した zip（伸長が失敗する）。"""
    _zip_member(path, member, b"<worksheet>" + b"abc" * 2000 + b"</worksheet>")
    raw = bytearray(path.read_bytes())
    start = 30 + len(member)
    raw[start:start + 8] = b"\xff" * 8
    path.write_bytes(bytes(raw))
    return path


def _bad_utf8_name(path: Path) -> Path:
    """名前を UTF-8 と宣言しながら読めないバイトを持つ zip（検査の途中で想定外の例外になる）。"""
    raw = bytearray(path.read_bytes())
    cd = find_cd(raw, "a.xml")
    struct.pack_into("<H", raw, cd + 8, struct.unpack_from("<H", raw, cd + 8)[0] | 0x800)
    raw[cd + 46] = 0xFF
    path.write_bytes(bytes(raw))
    return path


# ---- ページ指定・続きの範囲（純関数）----

_PAGE_SPECS = (None, "", "  ", "3", "2-5", "5-2", "1,3,5", "5,1,3-4,3", "0", "-1", "99", "1-1000000000000", "x", "1-x",
               "a-b", "1,,2", " 2 , 4 ", "3-", "-3", "1-3,2-4", "7,1-3,abc,500,9-12", "1-25,abc,30,0-0,8-9")


def _page_specs(run) -> None:
    """`_parse_page_spec`・`_resolve_pages`・`_scan_pages_with_lookback`・`xlsx_next_ranges` の入力の表。"""
    dr = run.dr
    rows = []
    for spec in _PAGE_SPECS:
        for total, max_count in ((10, 5), (25, 10), (3, 10), (1_000_000, 4)):
            ignored: list[str] = []
            rows.append([spec, total, max_count, dr._parse_page_spec(spec, total, max_count),
                         dr._parse_page_spec(spec, total, max_count, ignored), ignored])
    run.add("parse", rows)
    many_bad = ",".join(f"z{k}" for k in range(25))
    resolved = [[spec, total, dr._resolve_pages(spec, total, default, count, hard)]
                for spec in _PAGE_SPECS + ("1-10", "1-5", many_bad, "1-30," + many_bad)
                for total, default, count, hard in ((25, "1-10", 10, 20), (7, "1-5", 5, 10), (0, "1-5", 5, 10))]
    run.add("resolve", resolved)
    run.add("lookback", [[nos, dr._scan_pages_with_lookback(nos)] for nos in
                         ([], [1], [51], [52], [1, 300], [60, 61, 200], [120, 100])])
    run.add("next", [[args, dr.xlsx_next_ranges(*args)] for args in (
        (1, 1, 5, 11, 5, 11), (1, 1, 50, 200, 60, 300), (2, 3, 4, 8, 4, 20), (3, 2, 5, 9, 12, 9), (27, 1, 52, 1, 702, 5))])


SYNTHETIC: dict[str, Callable] = {
    "xlsx_layout": _xlsx_layout,
    "xlsx_cells": _xlsx_cells,
    "xlsx_keys": _xlsx_keys,
    "xlsx_dims": _xlsx_dims,
    "xlsx_errors": _xlsx_errors,
    "xlsx_bytesio": _xlsx_bytesio,
    "xlsx_time": _xlsx_time,
    "xlsx_cache": _xlsx_cache,
    "zip_guards": _zip_guards,
    "page_specs": _page_specs,
    **docs.SYNTHETIC,
}
