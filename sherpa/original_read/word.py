"""Word（python-docx）の段落・表・ヘッダー等の読み取り。"""
from __future__ import annotations

from typing import Callable

from .. import redact_keys
from . import base, failures, guard


# ---- Word（python-docx）----

_DOCX_TABLE_MAX = 20
_DOCX_TABLE_ROW_MAX = 50
_DOCX_NESTED_DEPTH_MAX = 3  # 表の中の表を辿る深さ
_DOCX_NESTED_ROWS_MAX = 200  # 1 つの入れ子の表から読む行数
_DOCX_EXTRA_ITEMS_MAX = 50  # ヘッダー・フッター／テキストボックス／脚注の各種別で返す件数
_DOCX_EXTRA_TEXT_MAX = 2000  # 1 件あたりの文字数

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _w(tag: str) -> str:
    return "{%s}%s" % (_W_NS, tag)


def _in_fallback(el) -> bool:
    """`mc:AlternateContent` の代替表現（Fallback）の中か（同じ図形が二重に数えられるのを避ける）。"""
    p = el.getparent()
    while p is not None:
        if isinstance(p.tag, str) and p.tag.endswith("}Fallback"):
            return True
        p = p.getparent()
    return False


def _el_paragraph_lines(root) -> list[str]:
    """XML 要素の下の段落（`w:p`）ごとの文字列（`w:t`・`w:tab`・`w:br` を連結）。"""
    lines = []
    for p in root.iter(_w("p")):
        buf = []
        for n in p.iter():
            if n.tag == _w("t") and n.text:
                buf.append(n.text)
            elif n.tag == _w("tab"):
                buf.append("\t")
            elif n.tag in (_w("br"), _w("cr")):
                buf.append("\n")
        lines.append("".join(buf))
    return lines


def _docx_headers_footers(doc, fin: Callable[[str], str | None]) -> tuple[list[dict], bool]:
    """リンクしていないヘッダー・フッター（段落と表の行）の文字。同じ種別で同じ文字は 1 つにする。戻り値の 2 つ目は途中で読めなくなったか。"""
    hf: list[dict] = []
    seen_hf: set[tuple[str, str]] = set()
    try:
        for si, sec in enumerate(doc.sections):
            for kind, part in (("header", sec.header), ("first_page_header", sec.first_page_header),
                               ("even_page_header", sec.even_page_header), ("footer", sec.footer),
                               ("first_page_footer", sec.first_page_footer),
                               ("even_page_footer", sec.even_page_footer)):
                if part.is_linked_to_previous:
                    continue
                lines = [p.text for p in part.paragraphs]
                for tb in part.tables:
                    for row in tb.rows:
                        lines.append(" | ".join(c.text for c in row.cells))
                text = fin("\n".join(lines))
                if text is None or (kind, text) in seen_hf:
                    continue
                seen_hf.add((kind, text))
                hf.append({"section": si, "kind": kind, "text": text})
    except Exception:
        return hf, True
    return hf, False


def _docx_textboxes(doc, body, fin: Callable[[str], str | None]) -> tuple[list[str], bool]:
    """本文とリンクしていないヘッダー・フッターの中のテキストボックスの文字（代替表現の中は除く・同じ文字は 1 つ）。戻り値の 2 つ目は途中で読めなくなったか。"""
    boxes: list[str] = []
    try:
        roots = [body]
        for sec in doc.sections:
            for part in (sec.header, sec.first_page_header, sec.even_page_header,
                         sec.footer, sec.first_page_footer, sec.even_page_footer):
                if not part.is_linked_to_previous:
                    roots.append(part._element)
        txs = [tx for root in roots for tx in root.iter(_w("txbxContent"))]
        for tx in txs:
            if _in_fallback(tx):
                continue
            text = fin("\n".join(_el_paragraph_lines(tx)))
            if text is not None and text not in boxes:
                boxes.append(text)
    except Exception:
        return boxes, True
    return boxes, False


def _docx_notes(doc, key: str, reltype: str, fin: Callable[[str], str | None]) -> tuple[list[dict], bool]:
    """脚注（`key="footnotes"`）または文末脚注（`"endnotes"`）の文字（区切り線は除く）。戻り値の 2 つ目は途中で読めなくなったか。"""
    notes: list[dict] = []
    try:
        from lxml import etree
        for rel in doc.part.rels.values():
            if rel.is_external or not rel.reltype.endswith(reltype):
                continue
            root = etree.fromstring(rel.target_part.blob)
            for fn in root.iter(_w(key[:-1])):
                if fn.get(_w("type")) in ("separator", "continuationSeparator", "continuationNotice"):
                    continue
                text = fin("\n".join(_el_paragraph_lines(fn)))
                if text is not None:
                    notes.append({"id": fn.get(_w("id")), "text": text})
    except Exception:
        return notes, True
    return notes, False


def _docx_unread_objects(body) -> int:
    """本文の中の文字を読めない図形・グラフ・埋め込みオブジェクトの件数（テキストボックスを持つ物と代替表現の中は除く・数えられなければ 0）。"""
    try:
        unread = 0
        for d in body.iter(_w("drawing"), _w("pict"), _w("object")):
            if _in_fallback(d) or any(True for _ in d.iter(_w("txbxContent"))):
                continue
            unread += 1
        return unread
    except Exception:
        return 0


def _put_extra(out: dict, key: str, items: list, unread: bool) -> int:
    """`out` に読めなかった印（`{key}_unread`）と上限までの項目（`key`）を足し、上限で切った件数を返す。"""
    if unread:
        out[f"{key}_unread"] = True
    if not items:
        return 0
    out[key] = items[:_DOCX_EXTRA_ITEMS_MAX]
    return max(0, len(items) - _DOCX_EXTRA_ITEMS_MAX)


def _docx_extras(doc, clean: Callable[[str], str] | None) -> dict:
    """本文の段落・表の外にある文字（ヘッダー・フッター・テキストボックス・脚注／文末脚注）と、読めない図形・グラフ等の件数。
    項目ごとに新しい伏せ字処理を掛け（本文の状態を持ち越さない）、件数・文字数の上限で切ったら `extras_clipped` に件数を返す。
    """
    out: dict = {}
    clipped = 0

    def _fin(t: str) -> str | None:
        nonlocal clipped
        t = t or ""
        if not t.strip():
            return None
        if clean is not None:
            t = redact_keys.KeyBlockRedactor(clean)(t)
        if len(t) > _DOCX_EXTRA_TEXT_MAX:
            clipped += 1
            t = t[:_DOCX_EXTRA_TEXT_MAX]
        return t

    # ① ヘッダー・フッター ② テキストボックス ③ 脚注・文末脚注 ④ 読めない図形の件数
    hf, unread = _docx_headers_footers(doc, _fin)
    clipped += _put_extra(out, "headers_footers", hf, unread)
    body = doc.element.body
    boxes, unread = _docx_textboxes(doc, body, _fin)
    clipped += _put_extra(out, "textboxes", boxes, unread)
    for key, reltype in (("footnotes", "/footnotes"), ("endnotes", "/endnotes")):
        notes, unread = _docx_notes(doc, key, reltype, _fin)
        clipped += _put_extra(out, key, notes, unread)
    unread_objects = _docx_unread_objects(body)
    if unread_objects:
        out["unread_objects"] = unread_objects  # 画像・グラフ・図・埋め込みオブジェクト（文字は読めない）
    if clipped:
        out["extras_clipped"] = clipped
    return out


def _docx_window_args(start, count, table_start, table_row_start) -> tuple[int, int, int, int]:
    """段落の窓（start・count）と表の窓（table_start・table_row_start）を整数に直す（読めない値は既定）。"""
    try:
        start = max(0, int(start or 0))
    except (TypeError, ValueError):
        start = 0
    try:
        count = max(1, int(count or 200))
    except (TypeError, ValueError):
        count = 200
    try:
        t_start = max(0, int(table_start or 0))
        r_start = max(0, int(table_row_start or 0))
    except (TypeError, ValueError):
        t_start, r_start = 0, 0
    return start, count, t_start, r_start


def _cell_with_nested(cell, depth: int, apply: Callable[[str], str]) -> tuple[str, int]:
    """セルの文字に、セルの中の表の行を ` | ` 連結で続ける。戻り値の 2 つ目は深さ・行数の上限で切った件数。"""
    val = apply(cell.text)
    nested = list(cell.tables)
    if not nested:
        return val, 0
    parts = [val] if val else []
    clipped = 0
    for nt in nested:
        if depth >= _DOCX_NESTED_DEPTH_MAX:
            clipped += 1
            continue
        for ri, nrow in enumerate(nt.rows):
            if ri >= _DOCX_NESTED_ROWS_MAX:
                clipped += 1
                break
            texts = []
            for c in nrow.cells:
                text, n = _cell_with_nested(c, depth + 1, apply)
                clipped += n
                texts.append(text)
            parts.append(" | ".join(texts))
    return "\n".join(parts), clipped


def _docx_cell_text(cell, apply: Callable[[str], str], tc_seen: dict[int, str], tc_keepalive: list) -> tuple[str, int]:
    """結合セルの初出だけを伏せ字に通し、以降は初出の結果を返す。戻り値の 2 つ目は入れ子の表を切った件数。"""
    tc = cell._tc
    tc_id = id(tc)
    if tc_id in tc_seen:
        return tc_seen[tc_id], 0
    tc_keepalive.append(tc)
    val, clipped = _cell_with_nested(cell, 1, apply)
    tc_seen[tc_id] = val
    return val, clipped


def _docx_table_rows(rows_all, row_limit: int, want_table: bool, r_start: int, row_window_hi: int,
                     budget: "base._TimeBudget", apply: Callable[[str], str], tc_seen: dict[int, str],
                     tc_keepalive: list) -> tuple[list[list[str]] | None, int]:
    """表の行を `row_limit` 行まで伏せ字に通し、出力行の窓（`r_start`..`row_window_hi`）の行のセル文字列を返す。
    戻り値の 1 つ目は時間切れなら None、2 つ目は入れ子の表を切った件数。
    """
    rows_out = []
    clipped = 0
    for ri, row in enumerate(rows_all):
        if ri >= row_limit:
            break
        if budget.tick():
            return None, clipped
        cells_out = []
        for cell in row.cells:
            text, n = _docx_cell_text(cell, apply, tc_seen, tc_keepalive)
            clipped += n
            cells_out.append(text)
        if want_table and r_start <= ri < row_window_hi:
            rows_out.append(cells_out)
    return rows_out, clipped


def docx_paragraphs(f, start: int = 0, count: int = 200,
                    clean: Callable[[str], str] | None = None, table_start: int = 0,
                    table_row_start: int = 0) -> dict:
    """段落（`i`＝絶対インデックス・`style`・`text`）と表（`table_start` から 20 表・各表は `table_row_start` から 50 行）を返す。
    表の続きは `table_start`／`table_row_start` を進めて呼び直す。
    `clean` は段落・表セルのテキストへ適用する。`clean` があれば `KeyBlockRedactor(clean)` を 1 個作り、`doc.iter_inner_content()`
    （段落と表の本文出現順）を辿って窓外の要素も含めて全て通す（出力は窓内のみ）。両方の窓が済むまで辿る（片方が残る間は窓外も状態のため辿る）。
    表の窓が最後の出力なら、その表は出力行の窓までしか辿らない。
    結合セルは `id(cell._tc)` で初出だけを通し、以降は初出の結果を再利用する（END の二重検出を防ぐ）。
    セルの中の表は `_DOCX_NESTED_DEPTH_MAX` 段まで行を ` | ` 連結でセル文字列に続ける（深さ・行数の上限を超えた分は `nested_tables_clipped` に件数）。
    最初の窓（`start`・`table_start`・`table_row_start` が全て 0）にだけ、`_docx_extras` の結果（ヘッダー・フッター・テキストボックス・脚注・
    読めない図形の件数）を載せる。
    """
    err = guard._precheck_office(f)
    if err is not None:
        return err
    try:
        import docx
        from docx.table import Table as _DocxTable
        doc = base._cached_load(f, lambda ff: docx.Document(ff))
    except Exception as exc:
        return failures.result(exc)
    start, count, t_start, r_start = _docx_window_args(start, count, table_start, table_row_start)
    try:
        cleaner = redact_keys.KeyBlockRedactor(clean) if clean is not None else None

        def _apply(s: str) -> str:
            return cleaner(s) if cleaner is not None else s

        total = len(doc.paragraphs)
        total_tables = len(doc.tables)
        table_window_hi = t_start + _DOCX_TABLE_MAX
        row_window_hi = r_start + _DOCX_TABLE_ROW_MAX
        tables_truncated = total_tables > table_window_hi

        out_paras: list[dict] = []
        tables_out: list[dict] = []
        p_idx = 0
        t_idx = 0
        # 結合セルは `row.cells` が同一の `_tc` を複数回返す。同じ `_tc` を 2 度ラッパーへ通すと END が重複して状態が壊れるため、
        # `id(cell._tc)` で初出のみ処理して結果を再利用する。`tc_keepalive` で `_tc` を生かし続け、GC による `id()` の再利用を防ぐ
        tc_seen: dict[int, str] = {}
        tc_keepalive: list = []
        nested_clipped = 0

        # 走査は「出力に残す最後の要素」を過ぎたら打ち切る。表は出力行の窓（row_window_hi）まで。窓より前の要素は状態のためだけに辿る
        budget = base._TimeBudget()
        for item in doc.iter_inner_content():
            if budget.tick(every=64):
                return dict(base._TIME_ERROR)
            paras_done = p_idx >= min(start + count, total)
            tables_done = t_idx >= min(table_window_hi, total_tables)
            if paras_done and tables_done:
                break
            if isinstance(item, _DocxTable):
                want_table = t_start <= t_idx < table_window_hi
                rows_all = item.rows
                n_rows = len(rows_all)
                # 出力窓の後ろに出力する要素が残るなら、この表の全行を状態のために辿る。残らないなら出力行の窓まで
                more_output_follows = (not paras_done) or (t_idx + 1 < min(table_window_hi, total_tables))
                row_limit = n_rows if more_output_follows else (row_window_hi if want_table else 0)
                rows_out, n = _docx_table_rows(rows_all, row_limit, want_table, r_start, row_window_hi, budget,
                                               _apply, tc_seen, tc_keepalive)
                if rows_out is None:
                    return dict(base._TIME_ERROR)
                nested_clipped += n
                if want_table:
                    if n_rows > row_window_hi:
                        tables_truncated = True
                    tables_out.append({"i": t_idx, "row_start": r_start,
                                       "total_rows": n_rows, "rows": rows_out})
                t_idx += 1
            else:
                in_window = start <= p_idx < start + count
                if paras_done and tables_done:
                    break
                cleaned = _apply(item.text)  # 窓外の段落も状態のために辿る（出力はしない）
                if in_window:
                    out_paras.append({"i": p_idx, "style": (item.style.name if item.style else None),
                                      "text": cleaned})
                p_idx += 1
        if budget.tick(every=1):
            return dict(base._TIME_ERROR)
        truncated = (start + count) < total or tables_truncated
        result = {"total": total, "total_tables": total_tables, "paragraphs": out_paras,
                  "tables": tables_out, "truncated": truncated}
        if nested_clipped:
            result["nested_tables_clipped"] = nested_clipped
        if start == 0 and t_start == 0 and r_start == 0:
            result.update(_docx_extras(doc, clean))
        return result
    except Exception as exc:
        return failures.result(exc)
