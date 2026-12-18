"""変換の前に確かめる、原本の大きさ・セル数・非圧縮の合計の上限。"""
from __future__ import annotations

import re
import zipfile
from pathlib import Path

from ...env_int import env_int
from .. import xlsx_guard


# Office/PDF 取り込みの入口サイズガード。openpyxl は全ブックをオブジェクトツリーに展開するため、
# ピークメモリが原本サイズの数倍〜数十倍になりうる。変換を試みる前に諦める安全弁。
_OFFICE_FILE_CAP_BYTES = env_int(
    "SHERPA_OFFICE_FILE_CAP_BYTES", 100 * 1024 * 1024, 1024 * 1024, 1024 * 1024 * 1024)
_PDF_FILE_CAP_BYTES = env_int(
    "SHERPA_PDF_FILE_CAP_BYTES", 100 * 1024 * 1024, 1024 * 1024, 1024 * 1024 * 1024)


def _office_size_exceeded(rp: Path, ext: str) -> bool:
    """変換前の入口サイズ超過判定（Office 系・PDF は別 cap）。stat 失敗はサイズ超過として扱わない（実読込の失敗は別経路が拾う）。"""
    cap = _PDF_FILE_CAP_BYTES if ext == ".pdf" else _OFFICE_FILE_CAP_BYTES
    try:
        return rp.stat().st_size > cap
    except OSError:
        return False


# xlsx セル数ガード: 圧縮後サイズ（`SHERPA_OFFICE_FILE_CAP_BYTES`）は圧縮率の高い xlsx を素通りさせるため、
# openpyxl を開く前にセル数の上限で止める。
_XLSX_CELL_CAP = env_int("SHERPA_XLSX_CELL_CAP", 2_000_000, 1_000, 100_000_000)

# Office 非圧縮サイズガード: zip の非圧縮サイズ合計（セントラルディレクトリの `ZipInfo.file_size` の和・本体は読まない）の上限。
# 素の docx/xlsx/pptx と、旧形式を OOXML へ前段変換した後のファイルの両方に適用する。
_OFFICE_UNCOMPRESSED_CAP_BYTES = env_int(
    "SHERPA_OFFICE_UNCOMPRESSED_CAP_BYTES", 500 * 1024 * 1024, 1024 * 1024, 4 * 1024 * 1024 * 1024)

_XLSX_DIMENSION_RE = re.compile(rb'<dimension\s+ref="([^"]*)"')
_XLSX_DIMENSION_SCAN_BYTES = 8192   # dimension はシート XML 先頭付近（sheetData 前）にある通例
_XLSX_CELL_REF_RE = re.compile(r'^([A-Za-z]+)(\d+)$')


def _xlsx_col_to_num(col: str) -> int:
    n = 0
    for c in col.upper():
        n = n * 26 + (ord(c) - ord("A") + 1)
    return n


def _xlsx_dimension_area(ref: str) -> int | None:
    """`<dimension ref="A1:XX9999"/>` の座標範囲 → セル数（行×列）。パース不能は None。"""
    ref = ref.strip()
    if not ref:
        return None
    parts = ref.split(":")
    if len(parts) not in (1, 2):
        return None
    cells = []
    for part in parts:
        m = _XLSX_CELL_REF_RE.match(part)
        if not m:
            return None
        cells.append((_xlsx_col_to_num(m.group(1)), int(m.group(2))))
    if len(cells) == 1:
        return 1
    (c1, r1), (c2, r2) = cells
    return (abs(c2 - c1) + 1) * (abs(r2 - r1) + 1)


def _xlsx_estimated_cell_count(rp: Path) -> int | None:
    """openpyxl でロードする前に、`xl/worksheets/sheetN.xml` の `<dimension ref="..."/>` だけを読んで全シートのセル数（面積）の和を見積もる。

    先頭 `_XLSX_DIMENSION_SCAN_BYTES` バイトだけ読む。`<dimension>` は自己申告のため、欠落/不正で None を返したら
    呼び出し側が `_xlsx_actual_cell_count`（実数カウント）へフォールバックする。壊れた zip/シート皆無は None。
    """
    try:
        with zipfile.ZipFile(rp) as zf:
            sheet_names = [n for n in zf.namelist()
                           if n.startswith("xl/worksheets/") and n.lower().endswith(".xml")]
            if not sheet_names:
                return None
            total = 0
            for name in sheet_names:
                with zf.open(name) as fh:
                    head = fh.read(_XLSX_DIMENSION_SCAN_BYTES)
                m = _XLSX_DIMENSION_RE.search(head)
                if not m:
                    return None
                area = _xlsx_dimension_area(m.group(1).decode("ascii", "ignore"))
                if area is None:
                    return None
                total += area
    except (OSError, zipfile.BadZipFile):
        return None
    loaded = xlsx_guard.cell_load(rp, _XLSX_CELL_CAP)   # dimension の過小申告・巨大な結合範囲を見逃さない
    return total if loaded is None else max(total, loaded)


def _xlsx_actual_cell_count(rp: Path, cap: int) -> int | None:
    """dimension の自己申告に頼らず、シート XML の実セル数と結合範囲の面積を数える（`xlsx_guard.cell_load`）。"""
    return xlsx_guard.cell_load(rp, cap)


def _office_uncompressed_total_bytes(rp: Path) -> int | None:
    """zip セントラルディレクトリだけを読み、全エントリの非圧縮サイズ（`ZipInfo.file_size`）の和を返す。壊れた zip・stat 不能は None。"""
    try:
        with zipfile.ZipFile(rp) as zf:
            return sum(info.file_size for info in zf.infolist())
    except (OSError, zipfile.BadZipFile):
        return None
