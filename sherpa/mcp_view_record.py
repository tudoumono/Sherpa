"""1 つの回答の中で画像として開いたページの記録と、道具の結果へ足す欄（PDF のページの画像・縮小一覧）。
設計: docs/design/codex.md「MCP の道具」

守ること: 記録は窓口のメモリだけに置く（ログ・ファイルに書かない）。結果に足すのは、頼まれた資料のページと回答全体の数だけ。
2 本の結果は窓口の外側の切り詰めにかけない（`mcp_server._BUDGET_EXEMPT_TOOLS`）ので、長さの決まっていない欄はここで上限まで切る。
"""
from __future__ import annotations

import threading

SECTION_PAGES_DEFAULT = 5
SECTION_PAGES_MIN, SECTION_PAGES_MAX = 1, 50
SECTION_PAGES_SETTING = "pdf_image_section_pages"  # 全体設定の名前（管理画面）
SECTION_PAGES_ENV = "SHERPA_MCP_IMAGE_SECTION_PAGES"  # 区切りの数（回答の側が管理画面の設定を鍵の文脈に入れる）
RANGES_CAP = 20  # `this_doc`・`not_viewed` に並べる範囲の数の上限
TEXT_CAP = 64  # 道具が返す、長さの決まっていない文字の欄（`printed_page`・`pages_ignored` の 1 件）の上限（文字）
PAGE_TOOL = "pdf_page_image"
SHEET_TOOL = "pdf_thumbnails"
SECTION_NOTICE = ("この回答で画像として開いたページが区切り（{n} ページ）に達しました。ここまでは途中までです。"
                  "続けるかは、この回答の中で決めてください。続けないときは、画像で見ていないページの範囲を回答に書いてください。")


def effective_section_pages(system_settings: dict | None) -> int:
    """区切りの数の実効値（全体設定 > 既定）。範囲の外・整数でない保存値は既定。`None` は保存済みの設定を読む（読めなければ既定）。"""
    if system_settings is None:
        try:
            from . import store
            system_settings = store.get_system_settings()
        except Exception:
            system_settings = {}
    raw = system_settings.get(SECTION_PAGES_SETTING) if isinstance(system_settings, dict) else None
    ok = isinstance(raw, int) and not isinstance(raw, bool) and SECTION_PAGES_MIN <= raw <= SECTION_PAGES_MAX
    return raw if ok else SECTION_PAGES_DEFAULT


def mcp_env(system_settings: dict | None) -> dict:
    """道具のサーバーへ渡す区切りの数。既定と同じなら何も渡さない（窓口が既定を使う）。"""
    pages = effective_section_pages(system_settings)
    return {} if pages == SECTION_PAGES_DEFAULT else {SECTION_PAGES_ENV: str(pages)}


def page_ranges(pages) -> str:
    """ページ番号の集まりを `"1-5,9"` の形にする（空は空文字）。"""
    return ",".join(_ranges(pages))


def _capped_ranges(pages) -> tuple[str, bool]:
    """`page_ranges` の先頭 `RANGES_CAP` 個の範囲だけ。戻り値は `(範囲の文字列, 切ったか)`。"""
    ranges = _ranges(pages)
    return ",".join(ranges[:RANGES_CAP]), len(ranges) > RANGES_CAP


def _bounded(result: dict) -> dict:
    """道具が返す、長さの決まっていない文字の欄を `TEXT_CAP` 文字で切った結果（切ったら `…_capped`）。切る所が無ければそのまま返す。"""
    out = result
    printed = result.get("printed_page")
    if isinstance(printed, str) and len(printed) > TEXT_CAP:
        out = {**out, "printed_page": printed[:TEXT_CAP], "printed_page_capped": True}
    ignored = result.get("pages_ignored")
    if isinstance(ignored, list) and any(isinstance(x, str) and len(x) > TEXT_CAP for x in ignored):
        out = {**out, "pages_ignored": [x[:TEXT_CAP] if isinstance(x, str) else x for x in ignored], "pages_ignored_capped": True}
    return out


def _ranges(pages) -> list[str]:
    out: list[str] = []
    start = prev = None
    for no in sorted(set(pages)):
        if prev is not None and no == prev + 1:
            prev = no
            continue
        if start is not None:
            out.append(str(start) if start == prev else f"{start}-{prev}")
        start = prev = no
    if start is not None:
        out.append(str(start) if start == prev else f"{start}-{prev}")
    return out


class ViewRecord:
    """1 つの回答で画像として開いたもの。数えるのは「資料 × ページ」の種類と、縮小一覧の枚数。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._pages: dict[str, set[int]] = {}
        self._images: set[str] = set()
        self._count = 0

    @property
    def count(self) -> int:
        with self._lock:
            return self._count

    def add(self, doc_id: str, image: str, page: int | None) -> tuple[bool, bool, int, list[int]]:
        """画像 1 枚（`image`＝置き場のパス）を記録する。`page` はページの画像のページ番号で、縮小一覧は None。
        戻り値は `(同じ画像を前にも返したか, 今回で数が増えたか, 回答全体の数, この資料で画像として開いたページ)`。
        守ること: 錠の中では何も待たない。
        """
        with self._lock:
            seen = image in self._images
            self._images.add(image)
            pages = self._pages.setdefault(doc_id, set())
            counted = not seen if page is None else page not in pages
            if page is not None:
                pages.add(page)
            if counted:
                self._count += 1
            return seen, counted, self._count, sorted(pages)


def annotate(record: ViewRecord, name: str, result, section_pages: int = SECTION_PAGES_DEFAULT):
    """成功したページの画像・縮小一覧の結果を記録に足し、見た数の欄を足した結果を返す（ほかの道具はそのまま返す）。
    ⓪ 2 本の結果（失敗も）の長さの決まっていない欄を切る ① 記録に足す ② `viewed` を足す ③ 同じ画像なら `already_viewed`
    ④ 数が区切りの倍数になった呼び出しだけに、区切りの知らせを足す。
    """
    if name not in (PAGE_TOOL, SHEET_TOOL) or not isinstance(result, dict):
        return result
    result = _bounded(result)
    if result.get("error"):
        return result
    doc_id, image = result.get("doc_id"), result.get("path")
    page = result.get("page") if name == PAGE_TOOL else None
    if not isinstance(doc_id, str) or not isinstance(image, str):
        return result
    if name == PAGE_TOOL and (isinstance(page, bool) or not isinstance(page, int)):
        return result
    section = section_pages if isinstance(section_pages, int) and not isinstance(section_pages, bool) and section_pages >= 1 \
        else SECTION_PAGES_DEFAULT
    seen, counted, in_answer, pages = record.add(doc_id, image, page)
    this_doc, this_doc_capped = _capped_ranges(pages)
    out = {**result, "viewed": {"in_answer": in_answer, "section_pages": section, "this_doc": this_doc}}
    if this_doc_capped:
        out["viewed"]["this_doc_capped"] = True
    if seen:
        out["already_viewed"] = True
    if counted and in_answer % section == 0:
        out["section_reached"] = True
        total = result.get("total_pages")
        rest = [no for no in range(1, total + 1) if no not in pages] if isinstance(total, int) and total > 0 else []
        if page is not None:
            out["next_page"] = next((no for no in rest if no > page), None)
        if rest:
            out["not_viewed"], capped = _capped_ranges(rest)
            if capped:
                out["not_viewed_capped"] = True
        out["notice"] = SECTION_NOTICE.format(n=section)
    return out
