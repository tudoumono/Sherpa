"""xlsx を openpyxl で開く前の大きさ検査: シート XML を流し読みして、実際のセル数と結合セルの範囲の面積を数える。
設計: docs/design/rag.md「人向け MD と RAG 正本の作り分け（マージの実際）」
"""
from __future__ import annotations

import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

_REF_RE = re.compile(r"^\$?([A-Za-z]+)\$?(\d+)$")
_MAX_DEPTH = 64
_READ_BYTES = 16 * 1024   # 上限を超えたとき、余分に展開せず止まるため小さく読む


def _col_num(col: str) -> int:
    n = 0
    for c in col.upper():
        n = n * 26 + (ord(c) - ord("A") + 1)
    return n


def merge_area(ref: str) -> int:
    """結合範囲 `A1:CV1000` の面積（行×列）。読めない形は 0。"""
    parts = ref.strip().split(":")
    if len(parts) not in (1, 2):
        return 0
    pts = []
    for part in parts:
        m = _REF_RE.match(part)
        if not m:
            return 0
        pts.append((_col_num(m.group(1)), int(m.group(2))))
    if len(pts) == 1:
        return 1
    (c1, r1), (c2, r2) = pts
    return (abs(c2 - c1) + 1) * (abs(r2 - r1) + 1)


def cell_load(rp: Path, cap: int) -> int | None:
    """全シートの「実セル数＋結合範囲とハイパーリンクの範囲の面積」の和。自己申告の dimension には頼らない。`cap` を超えた時点で打ち切る。
    壊れた zip・シート皆無は None。XML の壊れたシートは飛ばし、ほかのシートは数える。
    """
    try:
        with zipfile.ZipFile(rp) as zf:
            names = [n for n in zf.namelist() if n.startswith("xl/worksheets/") and n.lower().endswith(".xml")]
            if not names:
                return None
            total = 0
            for name in names:
                try:
                    total = _sheet_load(zf, name, total, cap)
                except ET.ParseError:
                    continue   # 壊れたシートは openpyxl 側で失敗する。数えた分は持ち越す
                if total > cap:
                    return total
            return total
    except (OSError, zipfile.BadZipFile):
        return None


class _StopReading(Exception):
    """深すぎる入れ子か上限超えで、読み取りを途中で止める合図。"""


class _LoadCounter:
    """XMLParser の受け手: 要素の木を作らず、深さとセル数・面積だけを数える。"""

    def __init__(self, total: int, cap: int) -> None:
        self.total, self.cap, self.depth = total, cap, 0

    def start(self, tag: str, attrib: dict[str, str]) -> None:
        self.depth += 1
        if self.depth > _MAX_DEPTH:
            self.total = self.cap + 1
            raise _StopReading
        local = tag.rsplit("}", 1)[-1]
        if local == "c":
            self.total += 1
        elif local in ("mergeCell", "hyperlink"):   # openpyxl はどちらも範囲の全セルを作る
            self.total += merge_area(attrib.get("ref", ""))
        if self.total > self.cap:
            raise _StopReading

    def end(self, tag: str) -> None:
        self.depth -= 1


def _sheet_load(zf: zipfile.ZipFile, name: str, total: int, cap: int) -> int:
    """1 シートの実セル数・結合範囲・ハイパーリンクの範囲の面積を `total` に足す。深すぎる入れ子と `cap` 超えは `cap + 1` 以上を返す。"""
    counter = _LoadCounter(total, cap)
    parser = ET.XMLParser(target=counter)
    with zf.open(name) as fh:
        try:
            while chunk := fh.read(_READ_BYTES):
                parser.feed(chunk)
            parser.close()   # 途中で切れた XML はここで ParseError になる
        except _StopReading:
            pass
    return counter.total
