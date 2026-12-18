"""読み取りの道具の出力の固定のケース（read_around・read_doc・doc_outline・compare_documents・原本読取・file_head）。

資料の名前・本文はすべて架空のもの。
"""
from __future__ import annotations

from _read_tools_golden import FUTURE

_LINES = "".join(f"{i}行目の本文です。\n" for i in range(1, 41))
_KEY = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAexample\nQUJDREVGR0hJSktMTU5PUFFS\n-----END RSA PRIVATE KEY-----\n"
_HEADS = "# 第1章 概要\n本文\n## 1.1 目的\n本文\n### 1.1.1 細目 token=abc123\n#### 深い見出し\n#!/bin/sh\n  ## 字下げの見出し\n"
FILES = {
    "docs/手順書.md": _LINES,
    "docs/鍵つき.md": "前置き\n" + _KEY + "後ろ password=pw1 の行\n",
    "docs/見出し.md": _HEADS,
    "docs/多い見出し.md": "".join(f"## 見出し{i}\n" for i in range(230)),
    "docs/長い見出し.md": "# " + "長" * 400 + "\n",
    "docs/一行.txt": "あ" * 3000 + "\n二行目\n",
    "docs/仕様書.docx": {"kind": "docx", "paras": ["仕様の本文"]},
    "src/main.cbl": "       PROGRAM-ID. MAINPGM.\n       DISPLAY 'X'.\n",
    "docs/secret.key": "鍵\n",
    "docs/_重要度.txt": "高\n",
    ".git/notes.md": "版管理の中\n",
    "docs/バイナリ.bin": b"\x00\x01\x02\x00" * 64,
    "docs/空.md": "",
}
MD = {"docs/仕様書.docx.md": "# 仕様書\n仕様の本文（人間用）\n"}
RAG = {"docs/仕様書.docx.rag.md": "<!-- chunk:a1 -->\n仕様の本文（RAG 正本）\n"}
_SPEC = {"files": FILES, "md": MD, "rag": RAG}


def _ra(doc_id: str, **kw) -> dict:
    return {"tool": "read_around", "args": {"doc_id": doc_id, **kw.pop("args", {})}, **kw}


def _rd(doc_id: str, **kw) -> dict:
    return {"tool": "read_doc", "args": {"doc_id": doc_id, **kw.pop("args", {})}, **kw}


def _ol(doc_id: str, **kw) -> dict:
    return {"tool": "doc_outline", "args": {"doc_id": doc_id}, **kw}


_BAD_IDS = ["../../etc/passwd", "/etc/passwd", "docs\\x.md", "docs/a\x00.md", "docs//手順書.md", "",
            "docs/secret.key", "docs/_重要度.txt", ".git/notes.md", "docs/無い.md", "docs/バイナリ.bin", "docs",
            "docs/link.md", "docs/linkdir/手順書.md", "docs/fifo.md"]
_LINKS = {"kb/rt-golden/docs/link.md": "手順書.md", "kb/rt-golden/docs/linkdir": "."}

CASES: dict[str, dict] = {
    # ---- read_around ----
    "ra_window": {**_SPEC, "calls": [
        _ra("docs/手順書.md", args={"line": 10, "window": 2}), _ra("docs/手順書.md"),
        _ra("docs/手順書.md", args={"line": 1, "window": 0}), _ra("docs/手順書.md", args={"line": 40, "window": 500}),
        _ra("docs/手順書.md", args={"line": 39, "window": 3}, kw={"window_cap": 250}),
        _ra("docs/手順書.md", args={"line": 20, "window": 300}, kw={"window_cap": 250}),
        _ra("docs/手順書.md", args={"line": 5}, kw={"window_cap": 2}),
        _ra("docs/手順書.md", args={"line": 100, "window": 2}), _ra("docs/手順書.md", args={"line": "x"}),
        _ra("docs/手順書.md", args={"window": "y"}), _ra("docs/空.md")]},
    "ra_rejects": {**_SPEC, "symlinks": _LINKS, "fifos": ["docs/fifo.md"],
                   "calls": [_ra(d) for d in _BAD_IDS] + [
                       _ra("docs/手順書.md", scope=["src"]), _ra("src/main.cbl", kw={"layer": "docs"}),
                       _ra("docs/手順書.md", kw={"layer": "code"}), _ra("src/main.cbl", kw={"layer": "code"})]},
    "ra_office_derived": {**_SPEC, "calls": [_ra("docs/仕様書.docx"), _rd("docs/仕様書.docx"),
                                             _ol("docs/仕様書.docx")]},
    "ra_office_md_only": {"files": FILES, "md": MD, "calls": [_ra("docs/仕様書.docx"), _ra("docs/仕様書.docx",
                                                                                         kw={"layer": "code"})]},
    "ra_redaction": {**_SPEC, "calls": [_ra("docs/鍵つき.md", args={"line": 4, "window": 1}),
                                        _ra("docs/鍵つき.md", args={"line": 6, "window": 0}),
                                        _rd("docs/鍵つき.md", args={"start_line": 3}),
                                        _rd("docs/鍵つき.md", args={"start_line": 4})]},
    "ra_byte_budget": {**_SPEC, "calls": [
        _ra("docs/手順書.md", args={"line": 10, "window": 5}, kw={"tool_result_max_bytes": 300}),
        _ra("docs/手順書.md", args={"line": 10, "window": 5}, kw={"tool_result_max_bytes": 120}),
        _ra("docs/一行.txt", args={"line": 1, "window": 1}, kw={"tool_result_max_bytes": 400}),
        _ra("docs/一行.txt", args={"line": 1, "window": 1}, kw={"tool_result_max_bytes": 1})]},
    "ra_line_overflow": {"files": {"docs/巨大行.txt": "x" * (2 * 1024 * 1024 + 5) + "\n次の行\n"}, "calls": [
        _ra("docs/巨大行.txt", args={"line": 1, "window": 1}, kw={"tool_result_max_bytes": 200}),
        _rd("docs/巨大行.txt", kw={"tool_result_max_bytes": 200}), _ol("docs/巨大行.txt"),
        {"tool": "file_head", "args": {"doc_id": "docs/巨大行.txt", "max_bytes": 50}}]},
    "ra_deadline_in_loop": {**_SPEC, "clock": {"jump_after": 1}, "calls": [
        _ra("docs/手順書.md", kw={"deadline": 2000.0})]},
    "rd_deadline_in_loop": {**_SPEC, "clock": {"jump_after": 1}, "calls": [_rd("docs/手順書.md", kw={"deadline": 2000.0})]},
    "ol_deadline_in_loop": {**_SPEC, "clock": {"jump_after": 1}, "calls": [_ol("docs/見出し.md", kw={"deadline": 2000.0})]},
    "read_deadline_closes_file": {**_SPEC, "clock": {"jump_after": 1}, "unclosed": True, "calls": [
        _ra("docs/手順書.md", kw={"deadline": 2000.0}), _rd("docs/手順書.md", kw={"deadline": 2000.0}),
        _ol("docs/見出し.md", kw={"deadline": 2000.0}), _ra("docs/手順書.md"), _rd("docs/手順書.md")]},
    "ra_encoding_caution": {"files": {"docs/化け.txt": "正しい行\n".encode() + b"\xff\xfe\x81 x\n" * 3 + "続き\n".encode() * 30},
                            "calls": [_ra("docs/化け.txt", args={"line": 2, "window": 1})]},
    # ---- read_doc ----
    "rd_paging": {**_SPEC, "calls": [
        _rd("docs/手順書.md"), _rd("docs/手順書.md", args={"start_line": 0}), _rd("docs/手順書.md", args={"start_line": 38}),
        _rd("docs/手順書.md", args={"start_line": 41}), _rd("docs/手順書.md", args={"start_line": "x"}),
        _rd("docs/手順書.md", args={"start_char": "y"}), _rd("docs/手順書.md", args={"start_line": 2, "start_char": 3}),
        _rd("docs/手順書.md", args={"start_line": 2, "start_char": 99}), _rd("docs/手順書.md", args={"start_char": -4}),
        _rd("docs/空.md"), _rd("docs/空.md", args={"start_line": 5}), _rd("docs/無い.md"),
        _rd("docs/手順書.md", args={"start_line": 30}, kw={"window_cap": 5})]},
    "rd_byte_budget": {**_SPEC, "calls": [
        _rd("docs/手順書.md", kw={"tool_result_max_bytes": 100}), _rd("docs/一行.txt", kw={"tool_result_max_bytes": 100}),
        _rd("docs/手順書.md", kw={"tool_result_max_bytes": 57}), _rd("docs/手順書.md", kw={"tool_result_max_bytes": 56}),
        _rd("docs/一行.txt", args={"start_char": 30}, kw={"tool_result_max_bytes": 100}),
        _rd("docs/一行.txt", kw={"tool_result_max_bytes": 1}), _rd("docs/一行.txt", kw={"tool_result_max_bytes": 3000})]},
    "rd_cache_reuse": {**_SPEC, "calls": [_rd("docs/手順書.md", args={"start_line": 5}, kw={"window_cap": 3}),
                                          _rd("docs/手順書.md", args={"start_line": 10}, kw={"window_cap": 3}),
                                          _rd("docs/手順書.md", args={"start_line": 50}, kw={"window_cap": 3})]},
    "rd_fstat_fails": {**_SPEC, "faults": {"sherpa.search_cache.read_meta_get": "oserror"},
                       "calls": [_rd("docs/手順書.md", args={"start_line": 39})]},
    # ---- doc_outline ----
    "ol_headings": {**_SPEC, "calls": [_ol("docs/見出し.md"), _ol("docs/多い見出し.md"), _ol("docs/長い見出し.md"),
                                       _ol("docs/見出し.md", kw={"tool_result_max_bytes": 20}), _ol("docs/無い.md"),
                                       _ol("docs/見出し.md", scope=["src"])]},
    # ---- compare_documents ----
    "compare": {"files": {"g1/設計.docx": {"kind": "docx", "paras": ["a"]}, "g2/設計.docx": {"kind": "docx", "paras": ["b"]},
                          "g2/設計_改.docx": {"kind": "docx", "paras": ["c"]}, "g1/a.md": "x\n"},
                "rag": {"g1/設計.docx.rag.md": "<!-- chunk:x1 -->\n旧の本文\n" + "共通の行\n" * 30,
                        "g2/設計.docx.rag.md": "<!-- chunk:y1 -->\n新の本文\n" + "共通の行\n" * 30,
                        "g2/設計_改.docx.rag.md": "<!-- chunk:z1 -->\n改の本文\n"},
                "calls": [
                    {"tool": "compare_documents", "args": {"left_doc_id": "g1/設計.docx", "right_doc_id": "g2/設計.docx"}},
                    {"tool": "compare_documents", "args": {"left_doc_id": "g1/設計.docx", "right_doc_id": "g2/設計.docx"},
                     "kw": {"tool_result_max_bytes": 60}},
                    {"tool": "compare_documents", "args": {"left_doc_id": "g1/a.md", "right_doc_id": "g2/設計.docx"}},
                    {"tool": "compare_documents", "args": {"source_doc_id": "g1/設計.docx", "target_generation": "g2"}},
                    {"tool": "compare_documents", "args": {"source_doc_id": "g1/設計.docx", "target_generation": "g9"}},
                    {"tool": "compare_documents", "args": {"left_doc_id": "g1/設計.docx", "right_doc_id": "g2/設計.docx"},
                     "scope": ["g1"]},
                    {"tool": "compare_documents", "args": {}}]},
    # ---- 原本読取 ----
    "office_readers": {"files": {
        "o/表.xlsx": {"kind": "xlsx", "sheets": {"一覧": {"A1": "項目", "B1": "値", "A2": "税率", "B2": 10, "A3": "secret=xyz",
                                                       "B3": "=1+1", "C5": "端"}, "空": {}},
                     "hidden_rows": {"一覧": [4]}, "hidden_cols": {"一覧": ["C"]}, "merged": {"一覧": ["A6:B6"]}},
        "o/文書.docx": {"kind": "docx", "header": "ヘッダーの文", "paras": ["第一段落", "第二段落 token=abc", "第三段落"],
                       "tables": [[["表1-1", "表1-2"], ["表2-1", "表2-2"]]]},
        "o/資料.pptx": {"kind": "pptx", "slides": [{"texts": ["一枚目"], "notes": "ノートの文"},
                                                 {"texts": ["二枚目"], "table": [["a", "b"], ["c", "d"]]}]},
        "o/冊子.pdf": {"kind": "pdf", "pages": [{"lines": ["Page one text"]}, {"lines": ["Page two text"]}]},
        "o/偽.xlsx": "これは xlsx ではない\n", "o/secret.xlsx": {"kind": "xlsx", "sheets": {"s": {"A1": 1}}},
        "o/本文.md": "本文\n"}, "calls": [
        {"tool": "xlsx_sheets", "args": {"doc_id": "o/表.xlsx"}},
        {"tool": "xlsx_range", "args": {"doc_id": "o/表.xlsx", "sheet": "一覧"}},
        {"tool": "xlsx_range", "args": {"doc_id": "o/表.xlsx", "sheet": "一覧", "range": "A1:B3", "max_rows": 2,
                                        "max_cols": 1}},
        {"tool": "xlsx_range", "args": {"doc_id": "o/表.xlsx"}},
        {"tool": "xlsx_range", "args": {"doc_id": "o/表.xlsx", "sheet": "無い"}},
        {"tool": "docx_paragraphs", "args": {"doc_id": "o/文書.docx"}},
        {"tool": "docx_paragraphs", "args": {"doc_id": "o/文書.docx", "start": 1, "count": 1, "table_start": 0,
                                             "table_row_start": 1}},
        {"tool": "pptx_slides", "args": {"doc_id": "o/資料.pptx"}},
        {"tool": "pptx_slides", "args": {"doc_id": "o/資料.pptx", "pages": "2"}},
        {"tool": "pdf_pages", "args": {"doc_id": "o/冊子.pdf"}},
        {"tool": "pdf_pages", "args": {"doc_id": "o/冊子.pdf", "pages": "2", "text_offset": 5}},
        {"tool": "xlsx_sheets", "args": {"doc_id": "o/文書.docx"}},
        {"tool": "xlsx_sheets", "args": {"doc_id": "o/偽.xlsx"}},
        {"tool": "xlsx_sheets", "args": {"doc_id": "o/secret.xlsx"}},
        {"tool": "xlsx_sheets", "args": {"doc_id": "o/無い.xlsx"}},
        {"tool": "xlsx_sheets", "args": {"doc_id": "../o/表.xlsx"}},
        {"tool": "xlsx_sheets", "args": {"doc_id": "o/表.xlsx"}, "scope": ["zz"]},
        {"tool": "docx_paragraphs", "args": {"doc_id": "o/文書.docx"}, "kw": {"layer": "code"}},
        {"tool": "pdf_pages", "args": {"doc_id": "o/冊子.pdf"}, "kw": {"layer": "docs"}}]},
    "office_budget": {"files": {
        "o/表.xlsx": {"kind": "xlsx", "sheets": {"一覧": {f"{c}{r}": f"{c}{r}の値" * 3 for c in "ABCDEF" for r in range(1, 30)}},
                     "hidden_rows": {"一覧": [3, 25]}, "hidden_cols": {"一覧": ["E"]}, "merged": {"一覧": ["A20:B20", "E2:F2"]}},
        "o/広い.xlsx": {"kind": "xlsx", "sheets": {"s": {f"{c}1": "幅" * 200 for c in "ABCDEFGH"}}},
        "o/文書.docx": {"kind": "docx", "header": "ヘッダー" * 20, "paras": [f"段落{i}の本文" * 10 for i in range(20)],
                       "tables": [[[f"表{t}行{r}" * 5] for r in range(15)] for t in range(3)]},
        "o/表だけ.docx": {"kind": "docx", "tables": [[[f"行{r}" * 30] for r in range(10)]]},
        "o/資料.pptx": {"kind": "pptx", "slides": [{"texts": [f"スライド{i}" * 40]} for i in range(6)]},
        "o/冊子.pdf": {"kind": "pdf", "pages": [{"lines": [f"Page {i} line {k} text" for k in range(40)]} for i in range(4)]}},
        "calls": [
            {"tool": "xlsx_range", "args": {"doc_id": "o/表.xlsx", "sheet": "一覧"}, "kw": {"tool_result_max_bytes": 1500}},
            {"tool": "xlsx_range", "args": {"doc_id": "o/広い.xlsx", "sheet": "s"}, "kw": {"tool_result_max_bytes": 900}},
            {"tool": "xlsx_range", "args": {"doc_id": "o/広い.xlsx", "sheet": "s"}, "kw": {"tool_result_max_bytes": 60}},
            {"tool": "xlsx_sheets", "args": {"doc_id": "o/表.xlsx"}, "kw": {"tool_result_max_bytes": 30}},
            {"tool": "docx_paragraphs", "args": {"doc_id": "o/文書.docx"}, "kw": {"tool_result_max_bytes": 2500}},
            {"tool": "docx_paragraphs", "args": {"doc_id": "o/文書.docx"}, "kw": {"tool_result_max_bytes": 700}},
            {"tool": "docx_paragraphs", "args": {"doc_id": "o/文書.docx"}, "kw": {"tool_result_max_bytes": 200}},
            {"tool": "docx_paragraphs", "args": {"doc_id": "o/表だけ.docx"}, "kw": {"tool_result_max_bytes": 400}},
            {"tool": "pptx_slides", "args": {"doc_id": "o/資料.pptx"}, "kw": {"tool_result_max_bytes": 700}},
            {"tool": "pptx_slides", "args": {"doc_id": "o/資料.pptx"}, "kw": {"tool_result_max_bytes": 100}},
            {"tool": "pdf_pages", "args": {"doc_id": "o/冊子.pdf"}, "kw": {"tool_result_max_bytes": 1500}},
            {"tool": "pdf_pages", "args": {"doc_id": "o/冊子.pdf"}, "kw": {"tool_result_max_bytes": 300}},
            {"tool": "pdf_pages", "args": {"doc_id": "o/冊子.pdf"}, "kw": {"tool_result_max_bytes": 1}}]},
    "office_deadline": {"files": {"o/表.xlsx": {"kind": "xlsx", "sheets": {"s": {f"A{r}": r for r in range(1, 400)}}}},
                        "clock": {"jump_after": 2}, "calls": [
                            {"tool": "xlsx_range", "args": {"doc_id": "o/表.xlsx", "sheet": "s"}, "kw": {"deadline": 2000.0}},
                            {"tool": "xlsx_range", "args": {"doc_id": "o/表.xlsx", "sheet": "s"}}]},
    "pdf_page_image": {"files": {"o/冊子.pdf": {"kind": "pdf", "pages": [{"lines": ["Page one"]}, {"lines": ["Two"]}]}},
                       "calls": [
                           {"tool": "pdf_page_image", "args": {"doc_id": "o/冊子.pdf", "page": 1}},
                           {"tool": "pdf_page_image", "args": {"doc_id": "o/冊子.pdf", "page": "2", "dpi": 10000,
                                                               "region": [0, 0, 0.5, 0.5]}},
                           {"tool": "pdf_page_image", "args": {"doc_id": "o/冊子.pdf", "page": 1}},
                           {"tool": "pdf_page_image", "args": {"doc_id": "o/冊子.pdf", "page": 0}},
                           {"tool": "pdf_page_image", "args": {"doc_id": "o/冊子.pdf", "page": True}},
                           {"tool": "pdf_page_image", "args": {"doc_id": "o/冊子.pdf", "page": 9}},
                           {"tool": "pdf_page_image", "args": {"doc_id": "o/冊子.pdf", "page": 1, "region": "bad"}},
                           {"tool": "pdf_page_image", "args": {"doc_id": "o/無い.pdf", "page": 1}}]},
    # ---- file_head ----
    "file_head": {**_SPEC, "symlinks": _LINKS, "calls": [
        {"tool": "file_head", "args": {"doc_id": d}} for d in ("docs/手順書.md", "src/main.cbl", "docs/仕様書.docx",
                                                               "docs/secret.key", "docs/バイナリ.bin", "docs/link.md",
                                                               "docs/無い.md", "docs/_重要度.txt", ".git/notes.md")] + [
        {"tool": "file_head", "args": {"doc_id": "docs/手順書.md", "max_bytes": 40}},
        {"tool": "file_head", "args": {"doc_id": "docs/鍵つき.md", "max_bytes": 40}},
        {"tool": "file_head", "args": {"doc_id": "docs/手順書.md"}, "kw": {"tool_result_max_bytes": 120}},
        {"tool": "file_head", "args": {"doc_id": "docs/手順書.md"}, "kw": {"layer": "code"}},
        {"tool": "file_head", "args": {"doc_id": "src/main.cbl"}, "kw": {"layer": "code", "deadline": FUTURE}},
        {"tool": "file_head", "args": {"doc_id": "docs/手順書.md"}, "scope": ["src"]}]},
    "file_head_encoding": {"files": {"docs/化け.txt": "正しい行\n".encode() + b"\xff\xfe\x81 x\n" * 3 + "続き\n".encode() * 30},
                           "calls": [{"tool": "file_head", "args": {"doc_id": "docs/化け.txt"}}]},
}
