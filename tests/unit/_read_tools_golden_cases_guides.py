"""読み取りの道具の出力の固定のケース（PDF の見る所を決める手がかりの道具: pdf_bookmarks・pdf_thumbnails）。

資料の名前・しおりの題はすべて架空のもの。
"""
from __future__ import annotations

from _read_tools_golden import FUTURE, PAST

_OUTLINE = [
    {"title": "第1章 概要", "page": 1, "kids": [
        {"title": "1.1 目的", "page": 2, "action": True},
        {"title": "1.2 行き先なし"},
        {"title": "1.3 範囲 token=abc123", "page": 3, "kids": [{"title": "1.3.1 細目", "page": 3}]}]},
    {"title": "付録", "page": 6, "action": True},
    {"title": "第2章 手順", "page": 4},
]
_FILES = {
    "o/冊子.pdf": {"kind": "pdf_book", "pages": 6, "outline": _OUTLINE},
    "o/しおり無し.pdf": {"kind": "pdf_book", "pages": 3},
    "o/循環.pdf": {"kind": "pdf_book", "pages": 3, "loop": True,
                 "outline": [{"title": "A", "page": 1}, {"title": "B", "page": 2}]},
    "o/多い.pdf": {"kind": "pdf_book", "pages": 2,
                 "outline": [{"title": f"見出し {i:03d} " + "あ" * 30, "page": 1 + i % 2} for i in range(30)]},
    "o/長い題.pdf": {"kind": "pdf_book", "pages": 1, "outline": [{"title": "長" * 400, "page": 1}]},
    "o/壊れ.pdf": b"%PDF-1.4\nnot a pdf",
    "o/credentials.pdf": {"kind": "pdf_book", "pages": 1, "outline": [{"title": "秘匿", "page": 1}]},
    "o/メモ.txt": "本文\n",
    "外/別.pdf": {"kind": "pdf_book", "pages": 1, "outline": [{"title": "範囲の外", "page": 1}]},
}


def _nested(depth: int) -> list[dict]:
    node = {"title": f"L{depth}", "page": 1}
    for level in range(depth - 1, 0, -1):
        node = {"title": f"L{level}", "page": 1, "kids": [node]}
    return [node]


def _bm(doc: str, kw: dict | None = None, scope=None, **args) -> dict:
    call = {"tool": "pdf_bookmarks", "args": {"doc_id": doc, **args}}
    if kw:
        call["kw"] = kw
    if scope:
        call["scope"] = scope
    return call


def _th(doc: str, kw: dict | None = None, scope=None, **args) -> dict:
    return {**_bm(doc, kw, scope, **args), "tool": "pdf_thumbnails"}


_SHEET_FILES = {
    "o/冊子.pdf": {"kind": "pdf_book", "pages": 30, "fill": True},   # 文字を描かない（字体の違いで PNG の大きさが変わらないように）
    "o/壊れ.pdf": b"%PDF-1.4\nnot a pdf",
    "o/credentials.pdf": {"kind": "pdf_book", "pages": 2, "fill": True},
    "未取込/冊子.pdf": {"kind": "pdf_book", "pages": 2, "fill": True},
    "外/別.pdf": {"kind": "pdf_book", "pages": 2, "fill": True},
}
_SHEET_RAG = {"o/冊子.pdf.rag.md": "x\n", "外/別.pdf.rag.md": "x\n"}

CASES: dict[str, dict] = {
    "pdf_bookmarks": {"files": _FILES, "calls": [
        _bm("o/冊子.pdf"), _bm("o/しおり無し.pdf"), _bm("o/循環.pdf"), _bm("o/長い題.pdf"), _bm("o/壊れ.pdf"),
        _bm("o/冊子.pdf", offset="5"), _bm("o/冊子.pdf", offset=99), _bm("o/冊子.pdf", offset=-1),
        _bm("o/冊子.pdf", offset=True), _bm("o/冊子.pdf", {"deadline": FUTURE}),
        _bm("o/credentials.pdf"), _bm("o/メモ.txt"), _bm("o/無い.pdf"), _bm("../o/冊子.pdf"), _bm(""),
        _bm("外/別.pdf", scope=["o"]), _bm("o/冊子.pdf", scope=["o"]), _bm("o/冊子.pdf", {"layer": "code"}),
        _bm("o/冊子.pdf", {"layer": "docs"}), _bm("o/冊子.pdf", {"deadline": PAST})]},
    "pdf_bookmarks_limits": {"files": _FILES, "env": {"SHERPA_PDF_BOOKMARKS_MAX": "12"}, "calls": [
        _bm("o/多い.pdf"), _bm("o/多い.pdf", offset=12), _bm("o/多い.pdf", offset=24),
        _bm("o/多い.pdf", {"tool_result_max_bytes": 700}), _bm("o/多い.pdf", {"tool_result_max_bytes": 700}, offset=6),
        _bm("o/多い.pdf", {"tool_result_max_bytes": 1})]},
    "pdf_bookmarks_excluded": {"files": _FILES, "rules": [{"path": "o/冊子.pdf", "kind": "exclude"}], "calls": [
        _bm("o/冊子.pdf"), _bm("o/循環.pdf")]},
    "pdf_bookmarks_actions": {"files": {"o/行き先.pdf": {"kind": "pdf_book", "pages": 5, "outline": [
        {"title": "直接の行き先", "page": 3},
        {"title": "この PDF の中へのアクション", "page": 4, "action": True},
        {"title": "別のファイル（番号）", "extra": "/A << /S /GoToR /F (other.pdf) /D [3 /Fit] >>"},
        {"title": "別のファイル（名前）", "extra": "/A << /S /GoToR /F (other.pdf) /D (chapter1) >>"},
        {"title": "URI", "extra": "/A << /S /URI /URI (http://example.invalid/) >>"}]}},
        "calls": [_bm("o/行き先.pdf")]},
    "pdf_bookmarks_deep": {"files": {
        "o/深い.pdf": {"kind": "pdf_book", "pages": 2, "outline": _nested(17) + [{"title": "後ろ", "page": 2}]},
        "o/ちょうど.pdf": {"kind": "pdf_book", "pages": 2, "outline": _nested(15)}},
        "calls": [_bm("o/深い.pdf"), _bm("o/ちょうど.pdf")]},
    "pdf_bookmarks_long_title": {"files": {"o/大きい題.pdf": {"kind": "pdf_book", "pages": 1, "outline": [
        {"title": "概要 " + "長" * 9000, "page": 1},
        {"title": "token=" + "x" * 4080 + " sk-" + "a1B2" * 8 + " 後ろ", "page": 1},
        {"title": "password=pw-12345 の説明 " + "長い題 " * 2000, "page": 1}]}},
        "calls": [_bm("o/大きい題.pdf")]},
    "pdf_bookmarks_too_big": {"files": _FILES, "env": {"SHERPA_DOC_READ_MAX_BYTES": "100"}, "unclosed": True,
                              "calls": [_bm("o/冊子.pdf"), _bm("o/冊子.pdf", offset=-1)]},
    "pdf_thumbnails": {"files": _SHEET_FILES, "rag": _SHEET_RAG, "calls": [
        _th("o/冊子.pdf"), _th("o/冊子.pdf", pages="1-12"), _th("o/冊子.pdf", pages="13-24"),
        _th("o/冊子.pdf", pages="30,x,25-99,1"), _th("o/冊子.pdf", pages="1-30"), _th("o/冊子.pdf", pages="99"),
        _th("o/壊れ.pdf"), _th("未取込/冊子.pdf"), _th("o/credentials.pdf"), _th("o/無い.pdf"), _th("../o/冊子.pdf"),
        _th("外/別.pdf", scope=["o"]), _th("o/冊子.pdf", {"layer": "code"}), _th("o/冊子.pdf", {"deadline": PAST}),
        _th("o/冊子.pdf", {"layer": "docs", "deadline": FUTURE}, pages="5")]},
    "pdf_thumbnails_settings": {"files": _SHEET_FILES, "rag": _SHEET_RAG,
                                "env": {"SHERPA_PDF_THUMBNAILS_PAGES": "4", "SHERPA_PDF_THUMBNAILS_CELL_WIDTH": "120",
                                        "SHERPA_MCP_IMAGE_INPUT": "0"},
                                "calls": [_th("o/冊子.pdf"), _th("o/冊子.pdf", pages="2-9")]},
    "pdf_thumbnails_excluded": {"files": _SHEET_FILES, "rag": _SHEET_RAG, "rules": [{"path": "o", "kind": "exclude"}],
                                "calls": [_th("o/冊子.pdf"), _th("外/別.pdf")]},
    "pdf_thumbnails_too_big": {"files": _SHEET_FILES, "rag": _SHEET_RAG, "env": {"SHERPA_DOC_READ_MAX_BYTES": "100"},
                               "unclosed": True, "calls": [_th("o/冊子.pdf")]},
}
