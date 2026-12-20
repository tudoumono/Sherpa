"""通常の作成ファイルの選別と、登録するバイト列の検査。"""
from __future__ import annotations

import io
import os
import re
import stat
import struct
import zipfile
from pathlib import Path

from ...safe_open import open_file_nofollow_walk

_OFFICE = {
    ".xlsx": r"excel|エクセル|xlsx",
    ".docx": r"word|ワード|docx",
    ".pptx": r"powerpoint|パワーポイント|パワポ|pptx",
}
_MAX_EXPANDED = 64 * 1024 * 1024
_MAX_MEMBERS = 10000
_MAX_CELLS = 2_000_000


def expected_formats(message):
    """明示的な出力指定だけを拾う。入力資料名は指定に含めない。"""
    return {ext for ext, pattern in _OFFICE.items() if re.search(
        rf"(?<![a-z])(?:{pattern})\s*(?:形式)?(?:で|に)(?!(?:作成|出力|変換|保存)し(?:た(?!い)|てある)|作った)(?:作|出力|変換|保存|まと|して|書き出)",
        message, re.IGNORECASE)}


def is_work_file(path, folder, message):
    rel = path.relative_to(folder)
    if any(p.startswith((".", "~$", ".~")) or p == "__pycache__" for p in rel.parts):
        return True
    ext = path.suffix.lower()
    if ext in {".pyc", ".tmp", ".temp", ".bak", ".part", ".swp", ".crdownload"} or path.name.endswith("~"):
        return True
    if ext in {".py", ".pyw"}:
        return not re.search(r"\.py(?:\s|$|を|も|として|形式|[。、])|(?:python|パイソン)\s*(?:の)?(?:スクリプト|コード|プログラム|ファイル)|"
                             r"(?:スクリプト|コード|プログラム)をpython", message, re.IGNORECASE)
    if ext in {".sh", ".ps1", ".bat", ".cmd", ".js", ".ts", ".rb"}:
        return not re.search(r"スクリプト|コード|プログラム|" + re.escape(ext) + r"\b", message, re.IGNORECASE)
    if ext in {".log", ".out", ".err"} or path.stem.lower() in {"stdout", "stderr", "debug", "trace"}:
        return not re.search(r"ログ(?:を|も)(?:作|出力|保存|添付)|\.log\b", message, re.IGNORECASE)
    return False


def _check_package(data):
    from lxml import etree

    # ZipFile が全メンバーを構築する前に、通常の単一ディスク ZIP の目録を制限する。
    end = data.rfind(b"PK\x05\x06", -65557)
    if end < 0 or end + 22 > len(data) or not data.startswith(b"PK\x03\x04"):
        raise ValueError
    count, size, offset = struct.unpack_from("<HII", data, end + 10)
    if count > _MAX_MEMBERS or size > 4 * 1024 * 1024 or offset + size != end:
        raise ValueError
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        entries = package.infolist()
        if len(entries) != count or len(set(package.namelist())) != len(entries):
            raise ValueError
        if sum(e.file_size for e in entries) > min(_MAX_EXPANDED, len(data) * 200):
            raise ValueError
        for entry in entries:
            if entry.compress_type not in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED):
                raise ValueError
            # 全部品の CRC と XML の整形式を確認し、外部実体を含む文書型宣言は許さない。
            content = package.read(entry)
            if entry.filename.lower().endswith((".xml", ".rels")):
                parser = etree.XMLParser(resolve_entities=False, no_network=True)
                root = etree.fromstring(content, parser)
                if root.getroottree().docinfo.doctype:
                    raise ValueError


def _check_book(stream, blank):
    from openpyxl import load_workbook

    book = load_workbook(stream, read_only=True, keep_links=False)
    try:
        if not book.worksheets:
            raise ValueError
        populated = False
        budget = _MAX_CELLS
        for sheet in book.worksheets:
            if (sheet.max_row or 0) * (sheet.max_column or 0) > budget:
                raise ValueError
            sheet.reset_dimensions()
            for row in sheet.iter_rows(values_only=True):
                budget -= max(1, len(row))
                if budget < 0:
                    raise ValueError
                if any(v is not None and str(v).strip() for v in row):
                    populated = True
        if not populated and not blank:
            raise ValueError
    finally:
        book.close()


def _check_office(data, ext, blank):
    _check_package(data)
    stream = io.BytesIO(data)
    if ext == ".xlsx":
        _check_book(stream, blank)
    elif ext == ".docx":
        from docx import Document

        doc = Document(stream)
        if blank:
            return
        body = any(p.text.strip() and not p.style.style_id.startswith(("Heading", "Title", "Subtitle"))
                   for p in doc.paragraphs)
        for table in doc.tables:
            if not any((node.text or "").strip() for node in table._tbl.xpath(".//w:t")):
                raise ValueError
        if not (body or doc.inline_shapes or doc.tables):
            raise ValueError
    else:
        from pptx import Presentation

        slides = Presentation(stream).slides
        if not slides:
            raise ValueError
        for slide in slides:
            if not blank and not any(getattr(shape, "text", "").strip() or shape.has_table
                                     or shape.has_chart or not shape.is_placeholder and not shape.has_text_frame
                                     for shape in slide.shapes):
                raise ValueError


def validated_bytes(folder: Path, path: Path, message: str, limit: int) -> bytes:
    parts = path.relative_to(folder).parts
    if ".." in parts:
        raise ValueError
    fd = open_file_nofollow_walk(folder, parts)
    with os.fdopen(fd, "rb") as stream:
        meta = os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or not 0 < meta.st_size <= limit:
            raise ValueError
        if path.suffix.lower() in _OFFICE and meta.st_size > _MAX_EXPANDED:
            raise ValueError
        data = stream.read(meta.st_size + 1)
        if len(data) != meta.st_size or os.fstat(fd).st_ctime_ns != meta.st_ctime_ns:
            raise ValueError
    ext = path.suffix.lower()
    blank = bool(re.search(r"テンプレート|ひな形|雛形|空(?:の|白の?)(?:表|シート|ブック|文書|スライド|ファイル)|白紙|blank|template", message, re.IGNORECASE))
    if ext in _OFFICE:
        _check_office(data, ext, blank)
    elif ext == ".pdf":
        from pypdf import PdfReader

        if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-1024:]:
            raise ValueError
        pdf = PdfReader(io.BytesIO(data), strict=True)
        if pdf.is_encrypted or not pdf.pages or not pdf.pages[0].mediabox:
            raise ValueError
    elif ext in {".md", ".txt", ".csv", ".json", ".html", ".py"} and (b"\x00" in data or not data.strip()):
        raise ValueError
    return data
