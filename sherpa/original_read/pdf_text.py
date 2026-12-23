"""PDF（pdfplumber）のページの文字の読み取り。"""
from __future__ import annotations

import re
from typing import Callable

from .. import image_input, redact_keys
from . import base, failures, page_spec


# ---- PDF（pdfplumber）----

_PDF_PAGES_MAX = 10
_PDF_DEFAULT_PAGES = "1-5"
_PDF_NO_TEXT_NOTE = "文字なし（スキャンの可能性）"
_PDF_IMAGE_ONLY_NOTE = "文字なし・画像あり（スキャンの可能性・画像の中身は読めない）"
_PDF_DRAWING_ONLY_NOTE = "文字なし・画像なし（図形のみ）"
_PDF_BLANK_NOTE = "文字も画像も図形もない（白紙の可能性）"
_PDF_PAGE_TEXT_MAX_CHARS = 20000
_PDF_DRAWING_HINT_MIN = 10  # 線・矩形・曲線の合計がこの数以上のページは図・フローの可能性として画像の確認を促す
_PDF_VIEW_HINT = ("view_pages のページは文字層だけでは図・矢印・画像の中が読めない。"
                  "pdf_page_image(doc_id, page) で画像にして確かめる（読めないときは推定で補わない）")


def _pdf_lookback_clear(pdf, nos: list[int]) -> set[int]:
    """`nos` のうち、鍵ブロックの記号（`PRIVATE KEY`）が無いと確かめられたページ番号。
    軽い抽出器（pypdfium2）で文字を取り、空白を除いて見る。文字が取れない・開けない・例外のページは含めない（呼び出し元は従来どおり pdfplumber で辿る）。
    """
    stream = getattr(pdf, "stream", None)
    if not nos or stream is None:
        return set()
    clear: set[int] = set()
    try:
        import pypdfium2
        stream.seek(0)
        doc = pypdfium2.PdfDocument(stream)
        try:
            for no in nos:
                page = doc[no - 1]
                try:
                    tp = page.get_textpage()
                    try:
                        compact = re.sub(r"\s+", "", tp.get_text_range()).lower()
                    finally:
                        tp.close()
                finally:
                    page.close()
                if compact and "privatekey" not in compact:
                    clear.add(no)
        finally:
            doc.close()
    except Exception:
        return clear
    finally:
        try:
            stream.seek(0)
        except Exception:
            pass
    return clear


def _pdf_page_marks(page, text: str) -> dict:
    """ページの付帯情報。画像の件数（`image_count`）と、文字層が無いページの区別（画像あり／図形のみ／白紙）。"""
    try:
        n_img = len(page.images)
        n_draw = len(page.lines) + len(page.rects) + len(page.curves)
        # 矢じりや折れ線は少数でも図の候補。水平・垂直の罫線だけでは候補に足さない。
        diagram = n_draw >= _PDF_DRAWING_HINT_MIN or bool(page.curves) or (
            len(page.lines) >= 3 and any(line.get("width") and line.get("height") for line in page.lines))
    except Exception:
        n_img, n_draw = None, None
        diagram = False
    out: dict = {}
    if n_img:
        out["image_count"] = n_img
    if diagram:
        out["drawing_count"] = n_draw
    if not text.strip():
        out["no_text_layer"] = True
        if n_img is None:
            out["note"] = _PDF_NO_TEXT_NOTE
        elif n_img:
            out["note"] = _PDF_IMAGE_ONLY_NOTE
        elif n_draw:
            out["note"] = _PDF_DRAWING_ONLY_NOTE
        else:
            out["note"] = _PDF_BLANK_NOTE
            out["blank"] = True
    return out


def pdf_pages(f, pages: str | None = _PDF_DEFAULT_PAGES,
             clean: Callable[[str], str] | None = None, text_offset: int | None = None) -> dict:
    """ページのテキストを返す（1 回 10 ページ・1 ページ 20,000 文字まで）。文字層が無いページは `no_text_layer: true`＋`note`
    （画像あり＝スキャンの可能性／図形のみ／白紙の別）。画像のあるページは `image_count`（画像の中身は読めない）、図の候補は `drawing_count`。
    画像・図の候補・文字層が無い（白紙を除く）ページは `view_pages`（ページ番号）＋`view_hint`＝ページ画像（`pdf_page_image`）で確かめる案内。
    1 ページが 20,000 文字を超えるときは `text_truncated: true`＋`next_text_offset`。ページを 1 つだけ指定して `text_offset`（文字数）を渡すと、その位置から続きを返す。
    ページ指定が既定のまま・省略で残りがあれば `truncated`＋`pages_remaining`、範囲外・不正な指定は `pages_ignored`（有効が 0 ならエラー）。`clean` は切り詰める前に適用し、`KeyBlockRedactor(clean)` を
    ページ順で使い回す。走査は選択ページの `_KEY_LOOKBACK_PAGES` ページ前から最終ページまで行い、選択外は出力に残さない
    （前のページに `PRIVATE KEY` の記号が無いと確かめられたページは、状態が変わらないので抽出を省く）。
    """
    if base._too_big_fd(f):
        base._close_quiet(f)
        return dict(base._SIZE_ERROR)
    try:
        offset = int(text_offset) if text_offset is not None else 0
    except (TypeError, ValueError):
        offset = 0
    offset = max(offset, 0)
    try:
        import pdfplumber
        f.seek(0)
        pdf = base._cached_load(f, lambda ff: pdfplumber.open(ff))
    except Exception as exc:
        return failures.result(exc)
    try:
        cleaner = redact_keys.KeyBlockRedactor(clean) if clean is not None else None
        total = len(pdf.pages)
        nos, truncated, page_err, page_notes = page_spec._resolve_pages(pages, total, _PDF_DEFAULT_PAGES, 5, _PDF_PAGES_MAX)
        if page_err is not None:
            return {**page_err, **page_notes}
        if offset and len(nos) != 1:
            return {"error": "text_offset はページを 1 つだけ指定したときに使います", **page_notes}
        want = set(nos)
        # 鍵ブロックの状態は選択ページごとに直前 _KEY_LOOKBACK_PAGES ページから辿って確定し、出力だけ要求範囲に絞る（`clean` 無しは要求ページのみ）
        scan_nos = page_spec._scan_pages_with_lookback(nos) if (cleaner is not None and nos) else nos
        skip = _pdf_lookback_clear(pdf, [n for n in scan_nos if n not in want]) if cleaner is not None else set()
        out = []
        budget = base._TimeBudget()
        prev_no = None
        for no in scan_nos:
            if budget.tick(every=1):
                return dict(base._TIME_ERROR)
            if cleaner is not None and prev_no is not None and no != prev_no + 1:
                cleaner = redact_keys.KeyBlockRedactor(clean)  # 離れた区間へ前区間の状態を持ち越さない
            prev_no = no
            if no in skip:
                continue
            page = pdf.pages[no - 1]
            text = page.extract_text() or ""
            if cleaner is not None and text:
                text = cleaner(text)
            if no not in want:
                continue
            body = text[offset:offset + _PDF_PAGE_TEXT_MAX_CHARS]
            item = {"no": no, "text": body, **_pdf_page_marks(page, text)}
            if offset:
                item["text_offset"] = offset
            if len(text) > offset + _PDF_PAGE_TEXT_MAX_CHARS:
                item["text_truncated"] = True
                item["next_text_offset"] = offset + _PDF_PAGE_TEXT_MAX_CHARS
            out.append(item)
        view = [it["no"] for it in out if not it.get("blank")
                and (it.get("image_count") or it.get("drawing_count") or it.get("no_text_layer"))]
        hint = {"view_pages": view, "view_hint": image_input.pdf_view_hint(_PDF_VIEW_HINT)} if view else {}
        return {"total": total, "pages": out, "truncated": truncated, **hint, **page_notes}
    except Exception as exc:
        return failures.result(exc)


def pdf_scan(f, visit: Callable[[int, str, dict], bool], clean: Callable[[str], str] | None = None,
             max_pages: int = 200) -> dict:
    """検索用に PDF を 1 回だけ開き、先頭から `max_pages` ページまで順に `visit(ページ番号, 文字, 付帯情報)` へ渡す（False で止める）。
    文字は `KeyBlockRedactor(clean)` をページ順で使い回して伏せてから 1 ページ 20,000 文字までに切り、切ったら付帯情報に `text_truncated`。
    戻り値は `{"total": 総ページ数}`（時間の予算で止めたら `time_over: true` を足す）、開けない・読めないときは `{"error": ...}`。
    守ること: 解析済みオブジェクトのキャッシュに載せない。値を抜いたページは例外のときも閉じ、終わりに PDF と `f` を閉じる。
    """
    if base._too_big_fd(f):
        base._close_quiet(f)
        return dict(base._SIZE_ERROR)
    try:
        import pdfplumber
        f.seek(0)
        pdf = pdfplumber.open(f)
    except Exception:
        base._close_quiet(f)
        return {"error": "PDF を開けませんでした"}
    try:
        cleaner = redact_keys.KeyBlockRedactor(clean) if clean is not None else None
        try:
            total = len(pdf.pages)
        except Exception:
            return {"error": "PDF の読み取りに失敗しました"}
        budget = base._TimeBudget()
        for no in range(1, min(total, max_pages) + 1):
            if no % _PDF_PAGES_MAX == 1:
                budget = base._TimeBudget()
            if budget.tick(every=1):
                return {"total": total, "time_over": True}
            page = pdf.pages[no - 1]
            try:
                text = page.extract_text() or ""
                if cleaner is not None and text:
                    text = cleaner(text)
                marks = _pdf_page_marks(page, text)
            except Exception:
                return {"error": "PDF の読み取りに失敗しました", "total": total}
            finally:
                page.close()
            if len(text) > _PDF_PAGE_TEXT_MAX_CHARS:
                marks["text_truncated"] = True
            if not visit(no, text[:_PDF_PAGE_TEXT_MAX_CHARS], marks):
                break
        return {"total": total}
    finally:
        base._close_quiet(pdf)
        base._close_quiet(f)
