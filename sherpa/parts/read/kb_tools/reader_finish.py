"""原本読取の道具の結果を、結果のバイト上限に収めて仕上げる。"""
from __future__ import annotations

import re

from ..xlsx_range import _range_right_col, _xlsx_refresh_next
from . import base, reader_locator


# ツール名 → 切り詰め対象フィールド
_READER_CLIP_FIELD = {
    "xlsx_sheets": "sheets", "xlsx_range": "rows", "docx_paragraphs": "paragraphs",
    "pptx_slides": "slides", "pdf_pages": "pages", "file_head": "text",
}

def _shrink_xlsx_range_field(orig_range: str | None, n_rows: int, n_cols: int | None = None) -> str | None:
    """`orig_range`（`xlsx_range` が返した A1 レンジ）を、行が `n_rows` 行（列が `n_cols` 列）へ削減された場合の範囲に更新する。解析できなければ元の値のまま返す。"""
    if not orig_range or n_rows <= 0:
        return orig_range
    try:
        from openpyxl.utils.cell import range_boundaries
        from openpyxl.utils import get_column_letter
        min_col, min_row, max_col, _max_row = range_boundaries(orig_range)
        if n_cols is not None:
            max_col = min_col + max(n_cols, 1) - 1
        return f"{get_column_letter(min_col)}{min_row}:{get_column_letter(max_col)}{min_row + n_rows - 1}"
    except Exception:
        return orig_range

_A1_REF_RE = re.compile(r"^([A-Z]+)(\d+)")

def _xlsx_trim_extras(r: dict, last_row: int, last_col: int | None = None) -> dict:
    """`xlsx_range` の付帯欄（非表示の行・列、結合範囲、表示値）を、返す行・列の範囲（`last_row` まで・`last_col` 列目まで）に合わせて絞る。"""
    from openpyxl.utils import column_index_from_string
    from openpyxl.utils.cell import range_boundaries

    def _keep_ref(ref: str) -> bool:
        m = _A1_REF_RE.match(ref)
        return bool(m) and int(m.group(2)) <= last_row and (
            last_col is None or column_index_from_string(m.group(1)) <= last_col)

    out = dict(r)
    if out.get("hidden_rows"):
        out["hidden_rows"] = [x for x in out["hidden_rows"] if x <= last_row]
    if out.get("hidden_cols") and last_col is not None:
        out["hidden_cols"] = [x for x in out["hidden_cols"] if column_index_from_string(x) <= last_col]
    if out.get("merged"):
        keep = []
        for ref in out["merged"]:
            try:
                c0, r0, _c1, _r1 = range_boundaries(ref)
            except Exception:
                continue
            if r0 <= last_row and (last_col is None or c0 <= last_col):
                keep.append(ref)
        out["merged"] = keep
    for key in ("display", "display_format"):
        if out.get(key):
            out[key] = {k: v for k, v in out[key].items() if _keep_ref(k)}
    for key in ("hidden_rows", "hidden_cols", "merged", "display", "display_format"):
        if key in out and not out[key]:
            del out[key]
    return out

# 二分探索で 1 件も残せない場合に「先頭 1 件の text を切り詰めて残す」対象のツール（dict 要素が str の `text` を持つ形）。それ以外は 1 件も入らなければ空のまま返す
_SINGLE_ITEM_TEXT_FIELDS = frozenset({"pdf_pages"})

def _shrink_single_item_result(name: str, result: dict, doc_id: str, field: str,
                               item, tr_max_bytes: int) -> dict | None:
    """1 件も残せないとき、先頭 1 件だけを予算内へ切り詰めて `text_truncated: true` を立てて残す（番号と locator は保つ）。"""
    if not isinstance(item, dict):
        return None
    text0 = item.get("text")
    if not isinstance(text0, str) or not text0:
        return None

    def _build_one(txt: str) -> dict:
        it = {**item, "text": txt, "text_truncated": True}
        if name == "pdf_pages":
            it["next_text_offset"] = int(item.get("text_offset") or 0) + len(txt)  # 続きは text_offset にこの値を渡す
        r = dict(result)
        r[field] = [it]
        # 鍵ブロックの伏せ字は呼び出し元（`run_tool` の `_redact_deep`）が適用済みなので、ここでは掛け直さない
        return reader_locator._attach_doc_locator(name, r, doc_id)

    lo, hi, best_text = 0, len(text0), ""
    while lo <= hi:
        mid = (lo + hi) // 2
        if base._result_byte_size(_build_one(text0[:mid])) <= tr_max_bytes:
            best_text = text0[:mid]
            lo = mid + 1
        else:
            hi = mid - 1
    return _build_one(best_text)

_DOCX_EXTRA_LIST_KEYS = ("headers_footers", "textboxes", "footnotes", "endnotes")

def _fit_docx_extras(result: dict, budget: int) -> dict:
    """`docx_paragraphs` の追加欄（ヘッダー・フッター・テキストボックス・脚注）を `budget` バイトに収める。末尾の項目から落とし、落とした件数を `extras_clipped` に足して `truncated` を立てる。"""
    keys = [k for k in _DOCX_EXTRA_LIST_KEYS if result.get(k)]
    if not keys or base._result_byte_size({k: result[k] for k in keys}) <= budget:
        return result
    r = dict(result)
    cut = 0
    while keys and base._result_byte_size({k: r[k] for k in keys}) > budget:
        k = max(keys, key=lambda x: len(r[x]))
        r[k] = r[k][:-1]
        cut += 1
        if not r[k]:
            del r[k]
            keys.remove(k)
    r["extras_clipped"] = int(r.get("extras_clipped") or 0) + cut
    r["truncated"] = True
    return r

def _docx_tables_for(tables_orig: list[dict], flat_rows: list[tuple[int, object]], n_rows_keep: int) -> list[dict]:
    """表を先頭から通しで `n_rows_keep` 行だけ残した形にする（途中で切った表には `row_truncated`）。"""
    if n_rows_keep <= 0:
        return []
    counts: dict[int, int] = {}
    for ti, _row in flat_rows[:n_rows_keep]:
        counts[ti] = counts.get(ti, 0) + 1
    out = []
    for ti, t in enumerate(tables_orig):
        n = counts.get(ti, 0)
        if n <= 0:
            continue
        orig_rows = t.get("rows") or []
        nt = {**t, "rows": orig_rows[:n]}
        if n < len(orig_rows):
            nt["row_truncated"] = True
        out.append(nt)
    return out

def _docx_build(result: dict, paras: list[dict], tables_orig: list[dict], flat_rows: list[tuple[int, object]],
                doc_id: str, n_paras: int, n_rows_keep: int) -> dict:
    """段落を `n_paras` 件・表を通しで `n_rows_keep` 行にした結果を組み、`doc_id`／`locator` を付ける。"""
    r = dict(result)
    r["paragraphs"] = paras[:n_paras]
    r["tables"] = _docx_tables_for(tables_orig, flat_rows, n_rows_keep)
    # 合成元は呼び出し元（`run_tool`）の `_redact_deep` を通過済みなので、合成後に伏せ字を掛け直さない
    return reader_locator._attach_doc_locator("docx_paragraphs", r, doc_id)

def _docx_rescue_first_paragraph(result: dict, paras: list[dict], tables_orig: list[dict],
                                 flat_rows: list[tuple[int, object]], doc_id: str, best_n_rows: int,
                                 tr_max_bytes: int) -> dict | None:
    """段落が 1 件も入らないときに先頭の段落を切り詰めて救い、残りの予算で表の行数を決め直す。救えなければ None。"""
    # まず表を `best_n_rows` に固定したまま段落を救済する。それが「段落が空文字」または「予算超過」に終わる場合だけ、表を 0 行にして救済し直す
    fixed_tables_base = dict(result)
    fixed_tables_base["tables"] = _docx_tables_for(tables_orig, flat_rows, best_n_rows)
    shrunk = _shrink_single_item_result("docx_paragraphs", fixed_tables_base, doc_id,
                                        "paragraphs", paras[0], tr_max_bytes)
    shrunk_ok = (shrunk is not None and (shrunk.get("paragraphs") or [{}])[0].get("text")
                and base._result_byte_size(shrunk) <= tr_max_bytes)
    if not shrunk_ok:
        zero_tables_base = dict(result)
        zero_tables_base["tables"] = []
        shrunk = _shrink_single_item_result("docx_paragraphs", zero_tables_base, doc_id,
                                            "paragraphs", paras[0], tr_max_bytes)
    if shrunk is None:
        return None
    # 救済した段落を固定した上で、表の行数を残り予算に合わせて二分探索し直す
    def _with_tables(n_rows_keep: int) -> dict:
        r = dict(shrunk)
        r["tables"] = _docx_tables_for(tables_orig, flat_rows, n_rows_keep)
        return reader_locator._attach_doc_locator("docx_paragraphs", r, doc_id)

    lo, hi, rescued_n_rows = 0, len(flat_rows), 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if base._result_byte_size(_with_tables(mid)) <= tr_max_bytes:
            rescued_n_rows = mid
            lo = mid + 1
        else:
            hi = mid - 1
    final = _with_tables(rescued_n_rows)
    final["truncated"] = True
    final["byte_clipped"] = True  # バイト予算由来（件数上限と区別する計測用の印）
    return final

def _finish_docx_paragraphs_result(result: dict, doc_id: str, tr_max_bytes: int) -> dict:
    """`docx_paragraphs` 専用の仕上げ。段落だけでなく表（表→行）もバイト予算の削減対象にする。
    予算超過時は段落を先に確保（表 0 行で段落数を二分探索）し、余った予算で表の行を先頭の表から順に埋める（途中で打ち切ると `row_truncated`）。
    段落が 1 件も入らない場合は、まず表を `best_n_rows` に固定したまま先頭 1 段落を切り詰めて試す。それでも段落が空文字になる・予算を超える場合だけ、表を 0 行にして段落を切り詰め直し、残り予算で表の行数を改めて決める。
    """
    result = _fit_docx_extras(result, tr_max_bytes // 2)
    paras = [p for p in (result.get("paragraphs") or []) if isinstance(p, dict)]
    tables_orig = [t for t in (result.get("tables") or []) if isinstance(t, dict)]
    flat_rows: list[tuple[int, object]] = []
    for ti, t in enumerate(tables_orig):
        for row in (t.get("rows") or []):
            flat_rows.append((ti, row))

    full = _docx_build(result, paras, tables_orig, flat_rows, doc_id, len(paras), len(flat_rows))
    if base._result_byte_size(full) <= tr_max_bytes:
        return full
    tr_max_bytes = max(1, tr_max_bytes - base._BYTE_CLIP_MARK_BYTES)  # 計測用の印の分を予算から先に引く

    # 段落を先に確保する（表 0 行で段落数を二分探索）→ 余った予算で表の行を埋める（表を満量のまま段落を削ると、大きな表を持つ文書で段落が 1 件も返らなくなる）
    lo, hi, best_n_paras = 0, len(paras), 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if base._result_byte_size(_docx_build(result, paras, tables_orig, flat_rows, doc_id, mid, 0)) <= tr_max_bytes:
            best_n_paras = mid
            lo = mid + 1
        else:
            hi = mid - 1
    lo, hi, best_n_rows = 0, len(flat_rows), 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if base._result_byte_size(
                _docx_build(result, paras, tables_orig, flat_rows, doc_id, best_n_paras, mid)) <= tr_max_bytes:
            best_n_rows = mid
            lo = mid + 1
        else:
            hi = mid - 1
    if best_n_paras > 0:
        r = _docx_build(result, paras, tables_orig, flat_rows, doc_id, best_n_paras, best_n_rows)
        r["truncated"] = True
        r["byte_clipped"] = True  # バイト予算由来（計測用の印）
        return r

    # 段落が 1 件も入らない場合は、小さな表が入っていても早期に返さず、下の段落の救済へ進む（表しか無い docx は対象外）
    if paras:
        rescued = _docx_rescue_first_paragraph(result, paras, tables_orig, flat_rows, doc_id, best_n_rows,
                                               tr_max_bytes)
        if rescued is not None:
            return rescued
    r = _docx_build(result, paras, tables_orig, flat_rows, doc_id, 0, best_n_rows)
    r["truncated"] = True
    r["byte_clipped"] = True
    return r

_XLSX_ROW_TOO_LARGE_ERROR = ("1 行（または 1 セル）が大きすぎて返せません。max_cols を小さくするか、"
                              "列を絞った range（例 'B2:C2'）で読んでください")
_XLSX_ROW_COLS_CLIPPED_NOTE = "1 行が大きいため先頭の列だけ返した。右の列は next_cols_range、下の行は next_range を range に渡して続きを取る"
_READER_ZERO_ITEM_NOTE = "1 件が大きすぎて予算内に入らず 0 件で返した。範囲を絞って呼び直す"


def _xlsx_first_row_columns(result: dict, doc_id: str, first_row: list, tr_max_bytes: int) -> dict | None:
    """`xlsx_range` で 1 行も入らないとき、先頭 1 行を列で切って（入る列数を二分探索）返す。1 セルも入らなければ None。"""
    def _build(n_cols: int) -> dict:
        r = dict(result)
        r["rows"] = [first_row[:n_cols]]
        r["range"] = _shrink_xlsx_range_field(result.get("range"), 1, n_cols)
        r = _xlsx_trim_extras(r, reader_locator._row_start_from_a1_range(r["range"] or "") or 1, _range_right_col(r["range"], n_cols))
        r = _xlsx_refresh_next(r, result)
        r["truncated"] = True
        r["byte_clipped"] = True
        r["cols_clipped"] = True
        r["note"] = _XLSX_ROW_COLS_CLIPPED_NOTE
        return reader_locator._attach_doc_locator("xlsx_range", r, doc_id)

    lo, hi, best = 1, len(first_row), 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if base._result_byte_size(_build(mid)) <= tr_max_bytes:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    if best <= 0:
        return None
    return _build(best)


def _finish_reader_result(name: str, result: dict, doc_id: str, tr_max_bytes: int) -> dict:
    """原本読取ツール 6 本共通の仕上げ（`_redact_deep` の後に呼ぶ）。`doc_id`／`locator` の付与とバイト上限クリップを同時に行う（`locator` は `result[field]` から毎回作り直すので、クリップ後も構造と食い違わない）。
    二分探索は `doc_id`／`locator` を含めた最終形の JSON バイト数で判定する。エラー結果はそのまま。`docx_paragraphs` は表も削減対象にするため `_finish_docx_paragraphs_result` に委譲する。
    1 件も残せないとき、`pdf_pages` は先頭ページの本文を切って残し、`xlsx_range` は先頭行を列で切って残す（入らなければエラー）。それ以外は 0 件と `note` で返す（空のデータと取り違えさせない）。
    """
    if not (isinstance(result, dict) and not result.get("error")):
        return result
    if name == "docx_paragraphs":
        return _finish_docx_paragraphs_result(result, doc_id, tr_max_bytes)
    field = _READER_CLIP_FIELD.get(name)

    def _build(seq):
        r = dict(result)
        if field is not None and seq is not None:
            r[field] = seq
            if name == "xlsx_range":
                # 行を削った分だけ `range`（延いては locator）も実際の範囲へ合わせる
                r["range"] = _shrink_xlsx_range_field(result.get("range"), len(seq))
                if len(seq) < len(result.get(field) or []) and len(seq) > 0:
                    r = _xlsx_trim_extras(r, (reader_locator._row_start_from_a1_range(r["range"] or "") or 1) + len(seq) - 1)
                    r = _xlsx_refresh_next(r, result)
        # 合成元は `_redact_deep` を通過済みなので、合成後に伏せ字を掛け直さない
        return reader_locator._attach_doc_locator(name, r, doc_id)

    full_seq = result.get(field) if field is not None else None
    full = _build(full_seq)
    if field is None or not isinstance(full_seq, (list, str)) or base._result_byte_size(full) <= tr_max_bytes:
        return full
    tr_max_bytes = max(1, tr_max_bytes - base._BYTE_CLIP_MARK_BYTES)  # 計測用の印の分を予算から先に引く（印を足しても予算内）
    lo, hi, best = 0, len(full_seq), _build(full_seq[:0])
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = _build(full_seq[:mid])
        if base._result_byte_size(cand) <= tr_max_bytes:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    # 1 件も残せない場合は、対応済みのツール（`_SINGLE_ITEM_TEXT_FIELDS`）に限り先頭 1 件の text を予算内へ切り詰めて残す
    if (isinstance(full_seq, list) and full_seq and name in _SINGLE_ITEM_TEXT_FIELDS
            and not (best.get(field) if field is not None else None)):
        shrunk = _shrink_single_item_result(name, result, doc_id, field, full_seq[0], tr_max_bytes)
        if shrunk is not None:
            shrunk["truncated"] = True
            shrunk["byte_clipped"] = True  # バイト予算由来（件数上限と区別する計測用の印）
            return shrunk
    if isinstance(full_seq, list) and full_seq and not best.get(field):
        if name == "xlsx_range" and isinstance(full_seq[0], list):
            rescued = _xlsx_first_row_columns(result, doc_id, full_seq[0], tr_max_bytes)
            if rescued is not None:
                return rescued
            return {"error": _XLSX_ROW_TOO_LARGE_ERROR}
        best["note"] = _READER_ZERO_ITEM_NOTE
    best["truncated"] = True
    best["byte_clipped"] = True
    return best
