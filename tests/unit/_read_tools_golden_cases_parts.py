"""読み取りの道具の出力の固定のケース（モジュールの関数を直接呼ぶもの・外部境界の失敗で通す分岐）。

`{"fn": 関数名, "args": [...], "kw": {...}}` は `sherpa.parts.read.kb_tools` の下位モジュールの関数をそのまま呼ぶ。名前・本文はすべて架空のもの。
"""
from __future__ import annotations

from _read_tools_golden_cases import BASE, RAG_DERIVED, RAG_FILES, _es, _src

_BEGIN = "-----BEGIN RSA PRIVATE KEY-----"
_END = "-----END RSA PRIVATE KEY-----"
_TOKENS = ["", None, "設定 api_key=sk-ABCDEFGHIJKLMNOP1234 の行", "Authorization: Bearer-xyz", "passwd = hunter2",
           "AKIAABCDEFGHIJKLMNOP と ghp_ABCDEFGHIJKLMNOPQRSTUV", "xoxb-1234567890-abcdef", "AIzaSyABCDEFGHIJKLMNOPQRSTU",
           "jwt eyJhbGciOiJI.eyJzdWIiOiIx.abcdefgh", f"{_BEGIN}\nMIIEowIBAAKCAQEA\n{_END}\n後ろ", f"前\n{_BEGIN}\nMIIEow",
           f"QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo=\n{_END}\n後ろ", "普通の文"]


def _fn(name: str, *args, **kw) -> dict:
    return {"fn": name, "args": list(args), **({"kw": kw} if kw else {})}


_XLSX_RESULT = {"sheet": "一覧", "range": "B3:D10", "rows": [[f"r{r}c{c}" * 4 for c in range(3)] for r in range(8)],
                "truncated": False, "hidden_rows": [4, 9], "hidden_cols": ["C", "D"], "merged": ["B4:C4", "!!", "D9:D10"],
                "display": {"B3": "1", "D10": "2", "zz": "3"}, "display_format": {"C5": "0.0"}}
_XLSX_EVERY_ROW = {"sheet": "s", "range": "A1:B8", "rows": [[f"r{r}" * 6, "x" * 20] for r in range(8)], "truncated": False,
                   "hidden_rows": list(range(1, 9)), "merged": [f"A{r}:B{r}" for r in range(1, 9)],
                   "display": {f"A{r}": str(r) for r in range(1, 9)}}
_DOCX_RESULT = {"total": 4, "paragraphs": [{"i": i, "text": f"段落{i}" * 30} for i in range(4)],
                "tables": [{"i": 0, "row_start": 0, "total_rows": 6, "rows": [[f"t{r}"] * 3 for r in range(6)]},
                           {"i": 1, "row_start": 2, "total_rows": 3, "rows": [["u"]]}],
                "headers_footers": [{"kind": "header", "text": "頭" * 40}, {"kind": "footer", "text": "足"}],
                "textboxes": ["箱" * 30], "footnotes": [{"id": 1, "text": "脚" * 30}], "endnotes": [{"id": 2, "text": "末"}]}
_PPTX_RESULT = {"total": 2, "slides": [{"no": 1, "texts": ["一", "二"], "tables": [[["a", "b"]], "壊れた"], "notes": "ノ"},
                                       {"no": 3, "texts": [], "tables": [], "notes": None}, "壊れた"]}
_PDF_RESULT = {"total": 3, "pages": [{"no": 1, "text": "本文" * 80, "text_offset": 4}, {"no": 2, "note": "画像だけ"}]}
_ROW_RAG = ("<!-- chunk:r1 -->\n行1 の本文\n<!-- chunk:r2 -->\n行2 の本文\n<!-- chunk:r3 -->\n行3 の本文\n"
            "<!-- chunk:big -->\n" + "大きい本文" * 200 + "\n")
_CUT_RAG = "<!-- chunk:k1 -->\n本文1\n" + "x" * (2 * 1024 * 1024 + 10) + "\n<!-- chunk:k2 -->\n本文2\n"
_ROW_FILES = {**RAG_FILES, "sysC/行.docx": {"kind": "docx", "paras": ["x"]}, "sysC/切れ.docx": {"kind": "docx", "paras": ["y"]}}
_ROW_DERIVED = {**RAG_DERIVED, "sysC/行.docx.rag.md": _ROW_RAG, "sysC/切れ.docx.rag.md": _CUT_RAG}


def _item(cid: str, text: str = "検索用の短い文", **kw) -> dict:
    return {"chunk_id": cid, "parent_id": kw.pop("parent_id", None), "locator": None, "score": kw.pop("score", 1.0),
            "text": text, **kw}


_SCANNED = {"scanned": True, "over": False, "read_cut": False, "found_ids": {"$set": ["r1"]}}
_SCAN_CUT = {"scanned": True, "over": False, "read_cut": True, "found_ids": {"$set": []}}
_BIG_DOC = "BIGTERM 先頭\n" + ("y" * 99 + "\n") * (65 * 1024 * 1024 // 100 + 10)
_PAGE_DOC = "".join(f"{i}行目\n" for i in range(1, 260))

CASES: dict[str, dict] = {
    "fn_redact": {"calls": [_fn(n, t) for n in ("_redact_plain", "_redact", "_redact_keep_lines") for t in _TOKENS] + [
        _fn("_redact_deep", {"a": [f"前 {_BEGIN}", "MIIEowIBAAKCAQEA", {"b": f"{_END} 後"}], "n": 3, "f": None, "t": True}),
        _fn("_redact_deep", "token=abc")]},
    "fn_scope_and_sizes": {"calls": [
        *[_fn("_narrow_scope_by_prefix_raw", sp, pp) for sp, pp in (
            (None, None), ("$ALL", None), ("$ALL", "a/b"), (["a"], "a/b"), (["a/b"], "a"), (["a/b", "a/c", "x"], "a"), (["a"], "b"),
            (["a"], "/a"), (["a"], "a\\b"), (["a"], "a/../b"), (["a"], "///"), ([" a ", ""], " a/b/ "), (["a"], 5))],
        _fn("_narrow_scope_by_prefix", ["a"], "a/b"), _fn("_narrow_scope_by_prefix", ["a"], "b"),
        _fn("_result_byte_size", {"a": "あ"}), _fn("_result_byte_size", {"$bytes": "x"}), _fn("_result_byte_size", "\ud800"),
        _fn("_clip_cards", [{"n": i, "t": "x" * 50} for i in range(40)]),
        _fn("_clip_cards", [{"n": i, "t": "x" * 50} for i in range(5)], 3, 200),
        _fn("_clip_cards", [{"t": "x" * 500}], 30, 100), _fn("_clip_cards", [{"t": "x" * 500}], 30, 100, None, True),
        _fn("_clip_cards", [], 30, 100), _fn("_row_start_from_a1_range", "B3:D10"),
        _fn("_row_start_from_a1_range", "x"), _fn("_row_start_from_a1_range", None),
        _fn("_raise_if_past", None), _fn("_raise_if_past", 1.0), _fn("_raise_if_past", 1.0e8)]},
    "fn_hit_state": {"calls": [
        _fn("_set_hit_scores", [3.0, 1]), _fn("_set_hit_ranks", (2, 5)), _fn("pop_hit_scores"), _fn("pop_hit_scores"),
        _fn("pop_hit_ranks"), _fn("pop_hit_ranks"), _fn("_set_hit_scores", [9]), _fn("_set_hit_ranks", [1])]},
    "fn_reader_locator_error_with_body": {"calls": [_fn("_doc_reader_text_locator", n, {"error": "x", **r}) for n, r in (
        ("xlsx_sheets", {"sheets": [{"name": "a", "max_row": 1, "max_col": 1}]}), ("xlsx_range", {"rows": [["a"]]}),
        ("docx_paragraphs", {"paragraphs": [{"i": 0, "text": "p"}]}), ("pptx_slides", {"slides": [{"no": 1}]}),
        ("pdf_pages", {"pages": [{"no": 1, "text": "t"}]}), ("file_head", {"text": "t"}))]},
    "fn_reader_locator": {"calls": [_fn("_doc_reader_text_locator", n, r) for n, r in (
        ("xlsx_sheets", {"error": "x"}), ("xlsx_sheets", "not-a-dict"), ("xlsx_sheets", {"sheets": []}),
        ("xlsx_sheets", {"sheets": [{"name": "a", "max_row": 3, "max_col": 2},
                                    {"name": "b", "dims_estimated": True, "max_row": 9, "max_col": 4},
                                    {"name": "c", "dims_estimated": True, "max_row": None}, {"name": "d"}, "壊れた"]}),
        ("xlsx_range", {"rows": []}), ("xlsx_range", {"rows": [["a", 1], "x"], "range": "C7:D8"}),
        ("xlsx_range", {"rows": [["a"]], "sheet": "s"}), ("xlsx_range", {"rows": [["a"]], "range": "bad"}),
        ("docx_paragraphs", {"paragraphs": [], "tables": []}), ("docx_paragraphs", _DOCX_RESULT),
        ("docx_paragraphs", {"paragraphs": ["x"], "tables": [{"i": "a", "rows": [["v"]]}, {"rows": []}]}),
        ("docx_paragraphs", {"tables": [{"i": 2, "row_start": None, "rows": [["v"], "x"]}]}),
        ("pptx_slides", {"slides": []}), ("pptx_slides", _PPTX_RESULT), ("pdf_pages", {"pages": ["x"]}),
        ("pdf_pages", _PDF_RESULT), ("file_head", {"text": ""}), ("file_head", {"text": "head"}),
        ("unknown_reader", {"text": "x"}))] + [
        _fn("_attach_doc_locator", "file_head", {"text": "本文"}, "d/a.txt"),
        _fn("_attach_doc_locator", "file_head", {"text": ""}, "d/a.txt")]},
    "fn_xlsx_helpers": {"calls": [
        _fn("_shrink_xlsx_range_field", None, 3), _fn("_shrink_xlsx_range_field", "A1:C10", 0),
        _fn("_shrink_xlsx_range_field", "B3:D10", 2), _fn("_shrink_xlsx_range_field", "B3:D10", 2, 1),
        _fn("_shrink_xlsx_range_field", "B3:D10", 2, 0), _fn("_shrink_xlsx_range_field", "bogus", 2),
        _fn("_xlsx_trim_extras", _XLSX_RESULT, 5), _fn("_xlsx_trim_extras", _XLSX_RESULT, 5, 2),
        _fn("_xlsx_trim_extras", _XLSX_RESULT, 2, 1), _fn("_xlsx_trim_extras", {"rows": [], "merged": ["zz9"]}, 3),
        _fn("_xlsx_first_row_columns", _XLSX_RESULT, "o/a.xlsx", ["幅" * 300, "b"], 200),
        _fn("_xlsx_first_row_columns", _XLSX_RESULT, "o/a.xlsx", ["a", "b" * 300, "c"], 700)]},
    "fn_finish_reader": {"calls": [
        _fn("_finish_reader_result", "xlsx_range", {"error": "e"}, "o/a.xlsx", 100),
        _fn("_finish_reader_result", "xlsx_range", "not-a-dict", "o/a.xlsx", 100),
        _fn("_finish_reader_result", "xlsx_range", _XLSX_RESULT, "o/a.xlsx", 100000),
        _fn("_finish_reader_result", "xlsx_range", _XLSX_RESULT, "o/a.xlsx", 900),
        _fn("_finish_reader_result", "xlsx_range", _XLSX_RESULT, "o/a.xlsx", 520),
        _fn("_finish_reader_result", "xlsx_range", _XLSX_RESULT, "o/a.xlsx", 10),
        _fn("_finish_reader_result", "xlsx_range", _XLSX_EVERY_ROW, "o/a.xlsx", 450),
        _fn("_finish_reader_result", "xlsx_range", {**_XLSX_RESULT, "rows": [["幅" * 30, "y" * 600], ["z"]]}, "o/a.xlsx", 700),
        _fn("_finish_reader_result", "xlsx_sheets", {"sheets": "壊れた形"}, "o/a.xlsx", 10),
        _fn("_finish_reader_result", "pdf_pages", _PDF_RESULT, "o/a.pdf", 300),
        _fn("_finish_reader_result", "pdf_pages", {"pages": [{"no": 1, "text": ""}, {"no": 2}]}, "o/a.pdf", 10),
        _fn("_finish_reader_result", "pptx_slides", _PPTX_RESULT, "o/a.pptx", 100),
        _fn("_finish_reader_result", "file_head", {"text": "本文" * 100, "size": 1}, "d/a.txt", 120),
        _fn("_finish_reader_result", "other_tool", {"x": 1}, "d/a.txt", 1),
        _fn("_shrink_single_item_result", "pdf_pages", _PDF_RESULT, "o/a.pdf", "pages", "not-a-dict", 100),
        _fn("_shrink_single_item_result", "pdf_pages", _PDF_RESULT, "o/a.pdf", "pages", {"no": 2, "text": ""}, 100),
        _fn("_shrink_single_item_result", "docx_paragraphs", _DOCX_RESULT, "o/a.docx", "paragraphs",
            {"i": 0, "text": "長い" * 50}, 300),
        _fn("_fit_docx_extras", _DOCX_RESULT, 100000), _fn("_fit_docx_extras", _DOCX_RESULT, 150),
        _fn("_fit_docx_extras", {"paragraphs": []}, 1),
        *[_fn("_finish_docx_paragraphs_result", _DOCX_RESULT, "o/a.docx", b) for b in (100000, 1200, 800, 520, 470, 300, 90)],
        _fn("_finish_docx_paragraphs_result", {**_DOCX_RESULT, "paragraphs": [{"i": 0, "text": ""}]}, "o/a.docx", 300),
        _fn("_finish_docx_paragraphs_result", {"paragraphs": [], "tables": [{"i": 0, "rows": [["v" * 400]]}]}, "o/a.docx", 200)]},
    "fn_safe_paths": {"files": {**BASE, "docs/手順.md": "本文\n", "src/main.cbl": "       PROGRAM-ID. M.\n",
                                "docs/表.xlsx": {"kind": "xlsx", "sheets": {"s": {"A1": 1}}},
                                "sysB/表.xlsx": {"kind": "xlsx", "sheets": {"s": {"A1": 1}}}},
                      "md": {"docs/表.xlsx.md": "# 表\n"},
                      "symlinks": {"kb/rt-golden/docs/外.md": "/etc/hosts", "kb/rt-golden/docs/輪.md": "輪.md",
                                   "kb/rt-golden/docs/内.md": "手順.md"},
                      "rules": [{"path": "sysB", "kind": "exclude"}, {"path": "sysA/src", "kind": "priority",
                                                                       "outside_scope": True}],
                      "calls": [
        *[_fn("_safe_doc_path", "$W", d) for d in ("docs/手順.md", "docs/表.xlsx", "docs/外.md", "docs/輪.md", "docs/内.md",
                                                     "src/main.cbl")],
        _fn("_safe_doc_path", "$W", "src/main.cbl", layer="docs"), _fn("_safe_doc_path", "$W", "src/main.cbl", layer="code"),
        _fn("_safe_doc_path", "$W", "docs/表.xlsx", layer="code"), _fn("_safe_doc_path", "no-such-world", "docs/手順.md"),
        _fn("_safe_doc_path", "../bad", "docs/手順.md"),
        *[_fn("_safe_original_path", "$W", d, "$ALL", kinds="$K:" + k) for d, k in (
            ("docs/表.xlsx", "xlsx"), ("docs/手順.md", "head"), ("src/main.cbl", "head"), ("docs/表.xlsx", "head"),
            ("docs/外.md", "head"), ("docs/輪.md", "head"), ("docs/内.md", "head"), ("sysB/表.xlsx", "xlsx"),
            ("/etc/hosts", "head"), ("a/../b.md", "head"),
            (".git/x.md", "head"), ("docs/無い.xlsx", "xlsx"), ("docs/手順.md", "xlsx"))],
        _fn("_safe_original_path", "$W", "src/main.cbl", "$ALL", kinds="$K:head", layer="docs"),
        _fn("_safe_original_path", "$W", "docs/手順.md", ["sysA"], kinds="$K:head"),
        _fn("_safe_original_path", "$W", "sysA/src/calc.cbl", ["docs"], kinds="$K:head"),
        _fn("_safe_original_path", "no-such-world", "docs/手順.md", "$ALL", kinds="$K:head"),
        *[_fn("verify_doc_exists", d, "$W", sp) for d, sp in (
            ("docs/手順.md", "$ALL"), ("docs/手順.md", ["docs"]), ("docs/手順.md", ["src"]), ("sysB/docs/運用手順.md", "$ALL"),
            ("sysA/src/calc.cbl", ["docs"]), ("docs/無い.md", "$ALL"), ("sysA/docs/secret.env", "$ALL"))]]},
    "fn_open_helpers": {"files": {"docs/手順.md": "本文\n", "docs/別.md": "別\n"}, "calls": [
        _fn("_open_verified_original", {"$path": "kb/rt-golden"}, "docs/手順.md", {"$stat": "kb/rt-golden/docs/手順.md"}),
        _fn("_open_verified_original", {"$path": "kb/rt-golden"}, "docs/手順.md", {"$stat": "kb/rt-golden/docs/別.md"}),
        _fn("_open_verified_original", {"$path": "kb/rt-golden"}, "docs", {"$stat": "kb/rt-golden/docs"}),
        _fn("_open_verified_original", {"$path": "kb/rt-golden"}, "", {"$stat": "kb/rt-golden/docs"}),
        _fn("_open_verified_original", {"$path": "kb/rt-golden"}, "docs/無い.md", {"$stat": "kb/rt-golden/docs"}),
        _fn("_close_quiet_local", "$badclose"), _fn("_close_quiet_local", {"$open": "kb/rt-golden/docs/手順.md"}),
        _fn("_open_doc_stream", "$W", "docs/手順.md", "$ALL", None), _fn("_open_doc_stream", "$W", "docs/無い.md", "$ALL", None),
        _fn("_open_doc_stream", "$W", "docs/手順.md", ["src"], None)]},
    "os_open_fails": {"files": {"o/toctou.xlsx": {"kind": "xlsx", "sheets": {"s": {"A1": 1}}}, "d/toctou.md": "本文\n",
                                "d/toctou.txt": "本文\n"},
                      "os_fault": {"name": "toctou", "kind": "open"}, "calls": [
        {"tool": "xlsx_sheets", "args": {"doc_id": "o/toctou.xlsx"}}, {"tool": "file_head", "args": {"doc_id": "d/toctou.txt"}},
        {"tool": "read_around", "args": {"doc_id": "d/toctou.md"}}]},
    "os_fstat_nonregular": {"files": {"o/toctou.xlsx": {"kind": "xlsx", "sheets": {"s": {"A1": 1}}}, "d/toctou.md": "本文\n"},
                            "os_fault": {"name": "toctou", "kind": "fstat"}, "calls": [
        {"tool": "xlsx_sheets", "args": {"doc_id": "o/toctou.xlsx"}}, {"tool": "read_doc", "args": {"doc_id": "d/toctou.md"}}]},
    "os_inode_swapped": {"files": {"o/toctou.xlsx": {"kind": "xlsx", "sheets": {"s": {"A1": 1}}}},
                         "os_fault": {"name": "toctou", "kind": "inode"},
                         "calls": [{"tool": "xlsx_sheets", "args": {"doc_id": "o/toctou.xlsx"}}]},
    "os_fdopen_fails": {"files": {"o/toctou.xlsx": {"kind": "xlsx", "sheets": {"s": {"A1": 1}}}, "d/toctou.md": "本文\n"},
                        "os_fault": {"name": "toctou", "kind": "fdopen"}, "calls": [
        {"tool": "xlsx_sheets", "args": {"doc_id": "o/toctou.xlsx"}}, {"tool": "doc_outline", "args": {"doc_id": "d/toctou.md"}}]},
    "fn_rag_scan": {"files": _ROW_FILES, "rag": _ROW_DERIVED, "calls": [
        _fn("_scan_rag_md_chunks", "$W", "sysC/行.docx", "$ALL", None, [], None),
        _fn("_scan_rag_md_chunks", "$W", "sysC/無い.docx", "$ALL", None, ["r1"], None),
        _fn("_scan_rag_md_chunks", "$W", "sysC/行.docx", "$ALL", None, ["r3", "r1"], None),
        _fn("_scan_rag_md_chunks", "$W", "sysC/行.docx", "$ALL", None, ["r1", "r2", "big"], 10),
        _fn("_scan_rag_md_chunks", "$W", "sysC/行.docx", "$ALL", None, ["big"], None),
        _fn("_scan_rag_md_chunks", "$W", "sysC/切れ.docx", "$ALL", None, ["k2"], None),
        _fn("_region_text_from_scan", {"collected": {"a": "本文A", "b": "本文B"}, "order": ["b", "a"], "reader_cut": True},
            ["a", "b", "c"], 100, {}),
        _fn("_region_text_from_scan", {"collected": {"a": "本文A"}, "order": ["a"], "reader_cut": False}, ["a"], 3),
        _fn("_region_text_from_scan", {"collected": {}, "order": [], "reader_cut": False}, ["a"], 3, {}),
        _fn("_rag_md_region_text", "$W", "sysC/行.docx", "$ALL", None, ["r1", "r2"], 1000, {}),
        _fn("_rag_md_region_text", "$W", "sysC/無い.docx", "$ALL", None, ["r1"], 1000, {})]},
    "fn_chunk_tier": {"files": _ROW_FILES, "rag": _ROW_DERIVED, "calls": [
        _fn("_chunk_tier_texts", "$W", "sysC/行.docx", "$ALL", None,
            [_item("r1", row_group_chunk_ids=["r1", "r2"], hint="シート「一覧」A1:C2"), _item("r1b", row_group_chunk_ids=["r3"]),
             _item("r9", row_group_chunk_ids=["r9"]), _item("zz"), _item("r1")], _SCANNED, 5000, 5000),
        _fn("_chunk_tier_texts", "$W", "sysC/行.docx", "$ALL", None,
            [_item("r1", row_group_chunk_ids=["r1", "big"]), _item("r2", row_group_chunk_ids=["r2"], hint="長い位置の説明" * 5)],
            {}, 10, 200),
        _fn("_chunk_tier_texts", "$W", "sysC/無い.docx", "$ALL", None, [_item("r1", row_group_chunk_ids=["r1"])], {}, 100, 100),
        _fn("_chunk_tier_texts", "$W", "sysC/切れ.docx", "$ALL", None,
            [_item("k2", row_group_chunk_ids=["k2"]), _item("k3"), _item("k1")], _SCAN_CUT, 1000, 1000),
        _fn("_chunk_tier_texts", "$W", "sysC/行.docx", "$ALL", None, [_item("zz")], {**_SCANNED, "over": True}, 0, 0)]},
    "fn_parent_return": {"files": _ROW_FILES, "rag": _ROW_DERIVED,
                         "es": {"meta": {}, "parent": ["r1", "r2", "r3", "big"]}, "calls": [
        _fn("_resolve_parent_return", "$W", {
            "sysC/行.docx": [_item("r1", parent_id="p1", score=2.0, keyword_match=False, matched_fields=["labels"],
                                   row_group_exact_chunk_ids=["r2"]),
                             _item("r2", parent_id="p1", score=None, keyword_match=True, matched_fields=["text", "labels"])],
            "sysC/仕様書.docx": [_item("c1", parent_id=None, score=2.0, locator={"page": 2})],
            "sysC/別紙.docx": [_item("d1", parent_id="q", score=0.5)]}, "$ALL", None, 300),
        _fn("_resolve_parent_return", "$W", {"sysC/行.docx": [_item("r1", parent_id="p1")]}, "$ALL", None, 100000),
        _fn("_resolve_parent_return", "$W", {
            "sysC/行.docx": [_item("r1", parent_id="p1", row_group_chunk_ids=["r1", "r2"], hint="位置"),
                             _item("gone", parent_id="p1")]}, "$ALL", None, 40),
        _fn("_resolve_parent_return", "$W", {}, "$ALL", None, 100)]},
    "es_parent_region_capped": {"files": _ROW_FILES, "rag": _ROW_DERIVED, "es": {
        "meta": {}, "parent": [f"r{i}" for i in range(5000)], "bm25": [
            ["k1", 5.0, _src("sysC/行.docx", 2, "行1 の本文", ".docx", chunk_id="r1", parent_id="p1"),
             {"labels": ["<em>行</em>"]}]]}, "calls": [_es()]},
    "es_parent_per_doc_cap": {"files": _ROW_FILES, "rag": _ROW_DERIVED, "es": {"meta": {}, "parent": ["r1", "r2", "big"], "bm25": [
        ["k1", 5.0, _src("sysC/行.docx", 2, "行1 の本文", ".docx", chunk_id="r1", parent_id="p1")],
        ["k2", 4.0, _src("sysC/仕様書.docx", 2, "第1節", ".docx", chunk_id="c1", parent_id="p9")],
        ["k3", 3.0, _src("sysC/別紙.docx", 2, "別紙", ".docx", chunk_id="d1", parent_id="q1")]]},
        "calls": [_es(kw={"tool_result_max_bytes": 2600}), _es(kw={"tool_result_max_bytes": 1400})]},
    "es_row_group_chunk_tier": {"files": _ROW_FILES, "rag": _ROW_DERIVED, "embed": "ok", "es": {
        "meta": "embed", "parent": ["r1", "r2", "r3", "big"], "knn": [
            ["v1", 0.9, _src("sysC/行.docx", 2, "行1", ".docx", chunk_id="r1", parent_id="p1",
                             row_group={"chunk_ids": ["r1", "r2", "r3"], "locator": {"sheet": "一覧", "cell_range": "A1:C3"}},
                             vector_text="行のまとまり（検索用）")],
            ["v2", 0.8, _src("sysC/行.docx", 9, "消えた行", ".docx", chunk_id="gone", parent_id="p1")]]},
        "calls": [_es(args={"mode": "vector"}, kw={"tool_result_max_bytes": 700}), _es(args={"mode": "vector"})]},
    "rg_big_files": {"slow": True, "files": {"big/f00.txt": _BIG_DOC},
                     "hardlinks": {f"big/f{i:02d}.txt": "big/f00.txt" for i in range(1, 22)}, "calls": [
        {"tool": "ripgrep_search", "args": {"query": "BIGTERM"}, "kw": {"max_hits": 2}},
        {"tool": "ripgrep_search", "args": {"query": "BIGTERM"}, "kw": {"max_hits": 30, "tool_result_max_bytes": 20000}},
        {"tool": "read_doc", "args": {"doc_id": "big/f00.txt"}, "kw": {"tool_result_max_bytes": 300}},
        {"tool": "doc_outline", "args": {"doc_id": "big/f00.txt"}}]},
    "rd_cache_long_doc": {"files": {"d/長い.md": _PAGE_DOC}, "calls": [
        {"tool": "read_doc", "args": {"doc_id": "d/長い.md", "start_line": 10}},
        {"tool": "read_doc", "args": {"doc_id": "d/長い.md", "start_line": 20}},
        {"tool": "read_doc", "args": {"doc_id": "d/長い.md", "start_line": -5}},
        {"tool": "read_doc", "args": {"doc_id": "d/長い.md", "start_line": 300}}]},
    "pdf_page_image_render": {"files": {"o/冊子.pdf": {"kind": "pdf", "pages": [{"lines": ["Page one"]}, {"lines": ["Two"]}]}},
                              "rag": {"o/冊子.pdf.rag.md": "<!-- chunk:p1 -->\nPage one\n"}, "calls": [
        {"tool": "pdf_page_image", "args": {"doc_id": "o/冊子.pdf", "page": 1}},
        {"tool": "pdf_page_image", "args": {"doc_id": "o/冊子.pdf", "page": "2", "dpi": 10000, "region": [0, 0, 0.5, 0.5]}},
        {"tool": "pdf_page_image", "args": {"doc_id": "o/冊子.pdf", "page": 1}},
        {"tool": "pdf_page_image", "args": {"doc_id": "o/冊子.pdf", "page": 9}}]},
    "pdf_page_image_downscaled": {"files": {"o/横長.pdf": {"kind": "pdf", "wide": True, "pages": [{"lines": ["Wide"]}]}},
                                  "rag": {"o/横長.pdf.rag.md": "x\n"},
                                  "calls": [{"tool": "pdf_page_image", "args": {"doc_id": "o/横長.pdf", "page": 1}}]},
    "es_parent_all_gone": {"files": RAG_FILES, "rag": RAG_DERIVED, "es": {"meta": {}, "parent": ["gone2"], "bm25": [
        ["k1", 5.0, _src("sysC/仕様書.docx", 2, "取り込み時点の本文", ".docx", chunk_id="gone", parent_id="p1")]]},
        "calls": [_es()]},
    "pdf_page_image_too_big": {"files": {"o/冊子.pdf": {"kind": "pdf", "pages": [{"lines": ["Page one"]}]}},
                               "rag": {"o/冊子.pdf.rag.md": "x\n"}, "env": {"SHERPA_DOC_READ_MAX_BYTES": "100"},
                               "calls": [{"tool": "pdf_page_image", "args": {"doc_id": "o/冊子.pdf", "page": 1}},
                                         {"tool": "pdf_pages", "args": {"doc_id": "o/冊子.pdf"}}]},
    "fn_cards": {"files": BASE, "calls": [
        _fn("_card_claimed_doc_ids", {"evidence": {"grep": [{"doc_id": "a.md"}, {}], "edges": [{"doc": "b.cbl"}, {"x": 1}]}}),
        _fn("_card_claimed_doc_ids", {}),
        _fn("_card_verified_doc_ids", {"evidence": {"grep": [{"doc_id": "sysA/docs/料金設計.md"}],
                                                    "edges": [{"doc": "消えた.cbl"}]}}, "$W", "$ALL"),
        _fn("_card_verified_doc_ids", {"evidence": {"edges": [{"doc": "sysA/src/calc.cbl"}]}}, "$W", ["sysB"]),
        _fn("_card_edges_view", {"evidence": {"edges": ["壊れた", {"type": "INVOKES", "from": "A", "to": "B", "line": 0,
                                                                    "doc": "sysA/src/calc.cbl", "rule": "r1", "extra": 1},
                                                    {"line": None}, {}]}}),
        _fn("_card_edges_view", {"_verified_doc_ids": [], "evidence": {"edges": [
            {"type": "COPIES", "doc": "sysA/src/calc.cbl", "sources": [{"doc_id": "sysA/src/calc.cbl", "line": 1},
                                                                        {"doc_id": "sysA/docs/secret.env"}],
             "sources_overflow_count": 2}]}}, "$W", "$ALL"),
        _fn("_card_edges_view", {"evidence": None}),
        _fn("_card_sources_view", [{"doc_id": "sysA/src/calc.cbl", "line": i} for i in range(5)] + [
            {"doc_id": "消えた.cbl"}, {"file": "sysA/src/calc.cbl", "from_def": {"file": "消えた.cpy"}}], "$W", "$ALL", {}, 2),
        _fn("_card_source_ok", "sysA/docs/secret.env", "$W", "$ALL", {}),
        _fn("_card_source_ok", None, "$W", "$ALL", {}),
        _fn("_card_source_ok", "sysA/src/calc.cbl", "$W", ["sysA"], {"sysA/src/calc.cbl": False})]},
}
