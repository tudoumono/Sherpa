"""PDF のどこを見るかを決める手がかりの道具（`pdf_bookmarks`＝しおり・`pdf_thumbnails`＝縮小一覧）。
設計: docs/design/codex.md「MCP の道具」
"""
from __future__ import annotations

import time

from .... import grep_tool, image_input, worlds
from . import base, doc_paths, original

BOOKMARKS_MAX_ENV = "SHERPA_PDF_BOOKMARKS_MAX"
BOOKMARKS_MAX_DEFAULT = 200
THUMBNAILS_PAGES_ENV = "SHERPA_PDF_THUMBNAILS_PAGES"
THUMBNAILS_CELL_WIDTH_ENV = "SHERPA_PDF_THUMBNAILS_CELL_WIDTH"
_PDF_THUMBNAILS_NEXT = "path を `tools.view_image({path})` で開き、`image(r.image_url)` で見る（コマの上の数字が物理ページ番号）"


def _count_arg(raw) -> int | None:
    """0 以上の整数の引数（数字だけの文字列も受ける）。省略は 0、それ以外は None。"""
    if raw is None:
        return 0
    if isinstance(raw, str) and raw.strip().isdigit():
        raw = int(raw)
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else None


def _fit_bookmarks(result: dict, tr_max_bytes: int) -> dict:
    """最終形の JSON が `tr_max_bytes` を超えるときだけ、しおりを末尾から落として収める（`truncated`・`byte_clipped`・続きの `next_offset`）。"""
    if base._result_byte_size(result) <= tr_max_bytes:
        return result
    items = result["bookmarks"]
    start = result.get("offset", 0)

    def clipped(count: int) -> dict:
        out = {k: v for k, v in result.items() if k not in ("next_offset", "titles_truncated")}
        out.update({"bookmarks": items[:count], "truncated": True})
        if count:
            out["next_offset"] = start + count
        if any(it.get("title_truncated") for it in items[:count]):
            out["titles_truncated"] = True
        out["byte_clipped"] = True
        return out
    lo, hi = 0, len(items) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if base._result_byte_size(clipped(mid)) <= tr_max_bytes:
            lo = mid
        else:
            hi = mid - 1
    return clipped(lo)


def run_pdf_bookmarks(args: dict, world: str, sp, layer, deadline: float | None,
                      tr_max_bytes: int) -> tuple[dict, set, list, list]:
    """`pdf_bookmarks` を実行し、`run_tool` と同じ 4 つ組を返す。"""
    # ① 入口を確かめて原本を開く ② 引数を確かめる ③ しおりを PDF の順のまま読む ④ 伏せ字を通し、大きさに収める
    docs: set = set()
    doc_id = str(args.get("doc_id") or "")
    f, _resolved_doc_id, open_err = original._open_checked_original(doc_id, world, sp, layer, doc_paths._PDF_KINDS,
                                                                    deadline=deadline)
    if open_err is not None:
        return (open_err, docs, [], [])
    offset = _count_arg(args.get("offset"))
    if offset is None:
        doc_paths._close_quiet_local(f)
        return ({"error": "offset は 0 以上の整数で指定してください", "error_code": base._READ_INVALID_ARGS_ERROR_CODE},
                docs, [], [])
    from ....original_read import base as original_read_base, pdf_outline
    limit = base.env_int(BOOKMARKS_MAX_ENV, BOOKMARKS_MAX_DEFAULT, 10, 2000)
    with original_read_base.call_deadline(deadline):
        result = pdf_outline.pdf_bookmarks(f, offset=offset, limit=limit, clean=base._redact)
    if (deadline is not None and time.monotonic() > deadline
            and result.get("error") == original_read_base._TIME_ERROR["error"]):
        raise grep_tool.GrepDeadlineExceeded("読み取りがデッドラインを超えました")
    result = base._redact_deep(result)
    if result.get("error"):
        return (result, docs, [], [])
    docs.add(doc_id)
    return (_fit_bookmarks({"doc_id": doc_id, **result}, tr_max_bytes), docs, [], [])


def _thumbnail_pages(f, spec, per_sheet: int) -> tuple[list[int], int, dict, dict | None]:
    """ページ数を読み、並べるページを決める。戻り値は `(ページ番号, 全ページ数, 足す欄, 失敗の結果)`。
    省略は先頭から `per_sheet` ページ。並べるページより後ろにページが残れば `pages_remaining`・`next_pages`。"""
    from ....original_read import page_spec, pdf_outline
    total = pdf_outline.pdf_page_count(f)
    if total is None:
        return [], 0, {}, {"error": "PDF を開けませんでした（壊れている、またはパスワード付きです）",
                           "error_code": "pdf_thumbnails_open_failed"}
    nos, _trunc, err, notes = page_spec._resolve_pages(spec, total, f"1-{per_sheet}", per_sheet, per_sheet)
    extra = {k: v for k, v in notes.items() if k in ("pages_ignored", "pages_ignored_total", "pages_capped")}
    if err is not None:
        return [], total, {}, {**err, **extra}
    if nos[-1] < total:
        extra = {"pages_remaining": total - nos[-1], "next_pages": f"{nos[-1] + 1}-{min(nos[-1] + per_sheet, total)}", **extra}
    return nos, total, extra, None


def run_pdf_thumbnails(args: dict, world: str, sp, layer, *, deadline: float | None) -> tuple[dict, set, list, list]:
    """`pdf_thumbnails` を実行し、`run_tool` と同じ 4 つ組を返す。"""
    # ① 入口を確かめて原本を開く ② 並べるページを決める ③ 縮小一覧を派生領域へ描く ④ 置き場と並びを返す
    from .... import pdf_page_image
    from ....original_read import base as original_read_base
    docs: set = set()
    doc_id = str(args.get("doc_id") or "")
    f, resolved_doc_id, open_err = original._open_checked_original(doc_id, world, sp, layer, doc_paths._PDF_KINDS,
                                                                   deadline=deadline)
    if open_err is not None:
        return (open_err, docs, [], [])
    try:
        if original_read_base._too_big_fd(f):
            return (dict(original_read_base._SIZE_ERROR), docs, [], [])
        per_sheet = base.env_int(THUMBNAILS_PAGES_ENV, pdf_page_image.SHEET_PAGES_DEFAULT,
                                 pdf_page_image.SHEET_PAGES_MIN, pdf_page_image.SHEET_PAGES_MAX)
        cell_width = base.env_int(THUMBNAILS_CELL_WIDTH_ENV, pdf_page_image.SHEET_CELL_WIDTH_DEFAULT,
                                  pdf_page_image.SHEET_CELL_WIDTH_MIN, pdf_page_image.SHEET_CELL_WIDTH_MAX)
        nos, total, extra, err = _thumbnail_pages(f, str(args["pages"]) if args.get("pages") else None, per_sheet)
        if err is not None:
            return (err, docs, [], [])
        try:
            r = pdf_page_image.render_sheet(f, rag_root=worlds.derived_rag_dir(world), doc_id=resolved_doc_id,
                                            pages=nos, cell_width=cell_width)
        except pdf_page_image.RenderError as e:
            return ({"error": str(e), "error_code": f"pdf_thumbnails_{e.code}"}, docs, [], [])
    finally:
        doc_paths._close_quiet_local(f)
    out = {"doc_id": doc_id, "total_pages": total, "pages": nos, "path": r["path"], "width": r["width"], "height": r["height"],
           "layout": {"cols": r["cols"], "rows": r["rows"], "cell": r["cell"]},
           "cells": [{"page": no, "col": i % r["cols"] + 1, "row": i // r["cols"] + 1} for i, no in enumerate(nos)],
           "cache": r["cache"], "size_bytes": r["size_bytes"],
           "next": image_input.pdf_page_image_next(_PDF_THUMBNAILS_NEXT), **extra}
    if r["downscaled"]:
        out["downscaled"] = True
    docs.add(doc_id)
    return (out, docs, [], [])
