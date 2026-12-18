"""原本読取の道具の結果から、本文と位置（locator）を作る。"""
from __future__ import annotations

import re


def _row_start_from_a1_range(range_a1: str) -> int | None:
    """`"B3:D10"` 等の A1 range 文字列から開始行番号（3）を取り出す（解析できなければ None）。"""
    m = re.match(r"^[A-Za-z]+(\d+)", (range_a1 or "").split(":")[0])
    return int(m.group(1)) if m else None

def _xlsx_sheets_text_locator(result: dict) -> tuple[str | None, str | None]:
    """`xlsx_sheets` の結果からシートごとの大きさの本文と locator を組む。"""
    sheets = result.get("sheets") or []
    if not sheets:
        return None, None
    def _dims(s):
        if s.get("dims_estimated"):
            if s.get("max_row") is None or s.get("max_col") is None:
                return "大きさ不明（時間内に数えられず）"
            return f"約{s.get('max_row')}行×{s.get('max_col')}列（記録値・推定）"
        return f"{s.get('max_row', 0)}行×{s.get('max_col', 0)}列"
    text = "\n".join(f"{s.get('name')}: {_dims(s)}"
                     for s in sheets if isinstance(s, dict))
    return (text or None), "sheets"

def _xlsx_range_text_locator(result: dict) -> tuple[str | None, str | None]:
    """`xlsx_range` の結果から行番号つきの本文と `シート!範囲` の locator を組む。"""
    rows = result.get("rows") or []
    if not rows:
        return None, None
    sheet = result.get("sheet") or ""
    rng = result.get("range") or ""
    locator = f"{sheet}!{rng}" if sheet else (rng or "range")
    start_row = _row_start_from_a1_range(rng)
    lines = []
    for i, row in enumerate(rows):
        no = start_row + i if start_row is not None else i
        cells = row if isinstance(row, list) else []
        lines.append(f"{no}: " + "\t".join(str(c) for c in cells))
    return "\n".join(lines), locator

def _docx_text_locator(result: dict) -> tuple[str | None, str | None]:
    """`docx_paragraphs` の結果から段落・表・ヘッダー/フッター・テキストボックス・脚注の本文と、返した範囲の locator を組む。"""
    # 表（`tables`）も本文合成の対象にする（表しか無い docx で read_evidence が空にならないように）
    paras = [p for p in (result.get("paragraphs") or []) if isinstance(p, dict)]
    tables = [t for t in (result.get("tables") or []) if isinstance(t, dict)]
    if not paras and not tables:
        return None, None
    lines = [f"段落{p.get('i')}: {p.get('text', '')}" for p in paras]
    for t in tables:
        ti = t.get("i")
        row_start = t.get("row_start") or 0
        for ri, row in enumerate(t.get("rows") or []):
            cells = row if isinstance(row, list) else []
            lines.append(f"表{ti}行{row_start + ri}: " + "\t".join(str(c) for c in cells))
    for h in result.get("headers_footers") or []:
        lines.append(f"{'ヘッダー' if 'header' in str(h.get('kind')) else 'フッター'}: {h.get('text', '')}")
    lines += [f"テキストボックス: {t}" for t in result.get("textboxes") or []]
    lines += [f"脚注{n.get('id')}: {n.get('text', '')}" for n in result.get("footnotes") or []]
    lines += [f"文末脚注{n.get('id')}: {n.get('text', '')}" for n in result.get("endnotes") or []]
    text = "\n".join(lines)
    # locator は表の行範囲も含めて「実際に返した範囲」を表す（`paragraphs[s-e];tables[ts-te]rows[rs-re]`）。`InvestigationState._find` が locator 文字列で同一性を判定するため
    ids = [p.get("i") for p in paras]
    parts = []
    if ids:
        parts.append(f"paragraphs[{ids[0]}-{ids[-1]}]")
    if tables:
        t_ids = [t.get("i") for t in tables if isinstance(t.get("i"), int)]
        row_ranges = [(t.get("row_start"), len(t.get("rows") or [])) for t in tables]
        row_lo = [rs for rs, n in row_ranges if isinstance(rs, int) and n > 0]
        row_hi = [rs + n - 1 for rs, n in row_ranges if isinstance(rs, int) and n > 0]
        if t_ids:
            tables_part = f"tables[{min(t_ids)}-{max(t_ids)}]"
            if row_lo and row_hi:
                tables_part += f"rows[{min(row_lo)}-{max(row_hi)}]"
            parts.append(tables_part)
    locator = ";".join(parts) if parts else "paragraphs"
    return (text or None), locator

def _pptx_text_locator(result: dict) -> tuple[str | None, str | None]:
    """`pptx_slides` の結果からスライドの文字・表・ノートの本文と、スライド番号の locator を組む。"""
    # 表・ノートも本文合成の対象にする
    slides = [s for s in (result.get("slides") or []) if isinstance(s, dict)]
    if not slides:
        return None, None
    lines = []
    for s in slides:
        no = s.get("no")
        parts = [f"スライド{no}: " + " / ".join(s.get('texts') or [])]
        for ti, table in enumerate(s.get("tables") or []):
            for ri, row in enumerate(table if isinstance(table, list) else []):
                cells = row if isinstance(row, list) else []
                parts.append(f"スライド{no}表{ti}行{ri}: " + "\t".join(str(c) for c in cells))
        notes = s.get("notes")
        if notes:
            parts.append(f"スライド{no}ノート: {notes}")
        lines.append("\n".join(parts))
    text = "\n".join(lines)
    nos = [s.get("no") for s in slides]
    locator = f"slides[{','.join(str(n) for n in nos)}]" if nos else "slides"
    return text, locator

def _pdf_text_locator(result: dict) -> tuple[str | None, str | None]:
    """`pdf_pages` の結果からページごとの本文と、ページ番号の locator を組む。"""
    pages = [p for p in (result.get("pages") or []) if isinstance(p, dict)]
    if not pages:
        return None, None
    text = "\n".join(f"ページ{p.get('no')}: {p.get('text') or p.get('note') or ''}" for p in pages)
    nos = [p.get("no") for p in pages]
    locator = f"pages[{','.join(str(n) for n in nos)}]" if nos else "pages"
    return text, locator

def _file_head_text_locator(result: dict) -> tuple[str | None, str | None]:
    """`file_head` の結果の本文と locator `head` を返す。"""
    text = result.get("text")
    if not text:
        return None, None
    return text, "head"

def _doc_reader_text_locator(name: str, result: dict) -> tuple[str | None, str | None]:
    """原本読取ツール（6 本）の結果から `read_evidence`／根拠ゲートに載せる `text`（rows／paragraphs／slides／pages を 1 本の本文に連結・位置情報を行頭に付ける）と `locator` を組む。エラー・中身なしは `(None, None)`（空の read evidence を作らない）。"""
    if not isinstance(result, dict) or result.get("error"):
        return None, None
    if name == "xlsx_sheets":
        return _xlsx_sheets_text_locator(result)
    if name == "xlsx_range":
        return _xlsx_range_text_locator(result)
    if name == "docx_paragraphs":
        return _docx_text_locator(result)
    if name == "pptx_slides":
        return _pptx_text_locator(result)
    if name == "pdf_pages":
        return _pdf_text_locator(result)
    if name == "file_head":
        return _file_head_text_locator(result)
    return None, None

def _attach_doc_locator(name: str, r: dict, doc_id: str) -> dict:
    """結果へ `doc_id`／`locator` を足す（中身が無ければ足さない）。`text` は足さない（本文は構造の欄にあり、同じ本文を 2 回載せると応答が倍になる）。"""
    text, locator = _doc_reader_text_locator(name, r)
    return {**r, "doc_id": doc_id, "locator": locator} if text else r
