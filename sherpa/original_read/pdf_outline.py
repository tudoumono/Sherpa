"""PDF のしおり（目次の情報）とページ数の読み取り（pypdfium2）。"""
from __future__ import annotations

import ctypes
import re
import threading
from typing import Callable

from . import base


_BOOKMARKS_DEFAULT_LIMIT = 200
_BOOKMARKS_SCAN_MAX = 5000  # 数える上限（これより先のしおりは数えず `count_capped`）
_BOOKMARK_TITLE_MAX_CHARS = 300
_BOOKMARK_TITLE_READ_CHARS = 4096  # 題は、伏せ字にかける前にこの長さで切る
_CUT_WORD_RE = re.compile(r"[!-~]+\Z")
_BOOKMARK_MAX_DEPTH = 15  # これより深い階層のしおりは読まない（`depth_capped`）
_NO_BOOKMARKS_NOTICE = "この PDF にしおり（目次の情報）はありません。"
_PDF_OPEN_ERROR = {"error": "PDF を開けませんでした", "error_code": "pdf_open_failed"}
_pdfium_lock = threading.Lock()


def pdf_page_count(f) -> int | None:
    """PDF のページ数。開けなければ None。`f` は閉じない（読み取り位置は先頭へ戻す）。
    守ること: pdfium は 1 つの錠の中で呼ぶ。
    """
    with _pdfium_lock:
        try:
            import pypdfium2
            f.seek(0)
            pdf = pypdfium2.PdfDocument(f)
        except Exception:
            return None
        try:
            return len(pdf)
        except Exception:
            return None
        finally:
            base._close_quiet(pdf)
            try:
                f.seek(0)
            except Exception:
                pass


def _bookmark_page(bm, total: int) -> int | None:
    """しおりの行き先の物理ページ（1 始まり）。取れなければ None。
    守ること: この PDF の中へ飛ぶ行き先だけをページにする（別のファイルへ飛ぶ・URI などのアクションの行き先は、この PDF のページではない）。
    """
    try:
        import pypdfium2.raw as pdfium_c
        action = pdfium_c.FPDFBookmark_GetAction(bm)
        if action and pdfium_c.FPDFAction_GetType(action) != pdfium_c.PDFACTION_GOTO:
            return None
        dest = bm.get_dest()
        index = dest.get_index() if dest is not None else None
    except Exception:
        return None
    return index + 1 if isinstance(index, int) and 0 <= index < total else None


def _has_child(pdf, bm) -> bool:
    """しおりに子があるか。"""
    import pypdfium2.raw as pdfium_c
    return bool(pdfium_c.FPDFBookmark_GetFirstChild(pdf, bm))


def _bookmark_title(bm) -> tuple[str, bool]:
    """しおりの題の先頭 `_BOOKMARK_TITLE_READ_CHARS` 文字までと、そこで切ったかを返す。取れなければ空。
    守ること: 切った題は、切れ目にかかった ASCII の語を落として返す（秘密の文字列の途中で切れた残りを、伏せ字にかからない形で残さない）。
    """
    try:
        import pypdfium2.raw as pdfium_c
        size = (_BOOKMARK_TITLE_READ_CHARS + 1) * 2
        buffer = ctypes.create_string_buffer(size)
        need = pdfium_c.FPDFBookmark_GetTitle(bm, buffer, size)
        if need > size:
            buffer = ctypes.create_string_buffer(need)
            pdfium_c.FPDFBookmark_GetTitle(bm, buffer, need)
        cut = need - 2 > _BOOKMARK_TITLE_READ_CHARS * 2
        raw = memoryview(buffer)[:max(0, min(need - 2, _BOOKMARK_TITLE_READ_CHARS * 2))].tobytes()
        title = raw.decode("utf-16-le", errors="ignore")
    except Exception:
        return "", False
    return (_CUT_WORD_RE.sub("", title) if cut else title), cut


def _bookmark_item(bm, total: int, clean: Callable[[str], str] | None) -> dict:
    """しおり 1 件を `{level, title, page}` にする。行き先が取れなければ `page` は None。"""
    title, cut = _bookmark_title(bm)
    if clean is not None and title:
        title = clean(title)
    item = {"level": bm.level + 1, "title": title[:_BOOKMARK_TITLE_MAX_CHARS], "page": _bookmark_page(bm, total)}
    if cut or len(title) > _BOOKMARK_TITLE_MAX_CHARS:
        item["title_truncated"] = True
    return item


def pdf_bookmarks(f, offset: int = 0, limit: int = _BOOKMARKS_DEFAULT_LIMIT,
                  clean: Callable[[str], str] | None = None) -> dict:
    """しおりを PDF の木の順のまま返す（選ばない・並べ替えない）。`offset` 件目から `limit` 件まで。`f` はここで閉じる。
    戻り値は `total_pages`・`has_bookmarks`・`count`（全体の件数。`_BOOKMARKS_SCAN_MAX` で数えるのをやめたら `count_capped`・
    `_BOOKMARK_MAX_DEPTH` より深い階層を読まなかったら `depth_capped`）・
    `bookmarks`（`level` は 1 始まり・`page` は行き先の物理ページで取れなければ None）・`truncated`（残りがあれば `next_offset`）。
    しおりが無ければ `has_bookmarks: false` と `notice`。`clean` は題を返す長さへ切り詰める前に適用する。返す範囲のしおりは 1 件ごとに時間と期限を見る。
    守ること: pdfium は 1 つの錠の中で呼ぶ。
    """
    try:
        if base._too_big_fd(f):
            return dict(base._SIZE_ERROR)
        with _pdfium_lock:
            try:
                import pypdfium2
                f.seek(0)
                pdf = pypdfium2.PdfDocument(f)
            except Exception:
                return dict(_PDF_OPEN_ERROR)
            try:
                total = len(pdf)
                items: list[dict] = []
                count = 0
                capped = False
                depth_capped = False
                budget = base._TimeBudget()
                for bm in pdf.get_toc(max_depth=_BOOKMARK_MAX_DEPTH):
                    if count >= _BOOKMARKS_SCAN_MAX:
                        capped = True
                        break
                    wanted = offset <= count < offset + limit
                    if budget.tick(every=1 if wanted else 64):
                        return dict(base._TIME_ERROR)
                    if wanted:
                        items.append(_bookmark_item(bm, total, clean))
                    if not depth_capped and bm.level == _BOOKMARK_MAX_DEPTH - 1 and _has_child(pdf, bm):
                        depth_capped = True
                    count += 1
            except Exception:
                return {"error": "PDF のしおりの読み取りに失敗しました"}
            finally:
                base._close_quiet(pdf)
    finally:
        base._close_quiet(f)
    if not count:
        return {"total_pages": total, "has_bookmarks": False, "count": 0, "bookmarks": [], "notice": _NO_BOOKMARKS_NOTICE}
    more = offset + len(items) < count
    out = {"total_pages": total, "has_bookmarks": True, "count": count, "bookmarks": items,
           "truncated": more or capped or depth_capped}
    if offset:
        out["offset"] = offset
    if more:
        out["next_offset"] = offset + len(items)
    if capped:
        out["count_capped"] = True
    if depth_capped:
        out["depth_capped"] = True
    if any(it.get("title_truncated") for it in items):
        out["titles_truncated"] = True
    return out
