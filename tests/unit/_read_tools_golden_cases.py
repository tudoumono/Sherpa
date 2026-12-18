"""読み取りの道具の出力の固定のケース（入口の分岐・一覧の道具・ripgrep_search・es_search）。

ケースは `{files, rag, md, rules, settings, env, es, embed, neo, clock, faults, calls}`（意味は `_read_tools_golden`）。
資料の名前・本文はすべて架空のもの。
"""
from __future__ import annotations

from _read_tools_golden import FUTURE, PAST

_MD = "# 料金の規則\n\n## 割引\n割引率 DISCOUNT-RATE は 10 とする。\n\n## 税\n税率 TAX-RATE を掛ける。\n"
_CBL = "       IDENTIFICATION DIVISION.\n       PROGRAM-ID. CALCFEE.\n       COMPUTE X = Y * TAX-RATE.\n"
BASE = {
    "sysA/docs/料金設計.md": _MD,
    "sysA/src/calc.cbl": _CBL,
    "sysB/docs/運用手順.md": "# 運用\n\n夜間バッチで TAX-RATE を読み込む。\n",
    "sysB/.git/config": "TAX-RATE in vcs\n",
    "sysA/docs/secret.env": "TAX-RATE=1\n",
}
_DOCX = {"kind": "docx", "paras": ["仕様の本文"]}
_RAG = ("<!-- chunk:c1 -->\n第1節 料金の算出 TAX-RATE を使う。\n<!-- chunk:c2 -->\n第2節 端数の扱い。\n"
        "<!-- chunk:c3 -->\n第3節 例外の扱い。\n<!-- chunk:c4 -->\n第4節 付録。\n")
RAG_FILES = {**BASE, "sysC/仕様書.docx": _DOCX, "sysC/別紙.docx": _DOCX, "sysC/設計.md": "# 設計\n本文\n"}
RAG_DERIVED = {"sysC/仕様書.docx.rag.md": _RAG, "sysC/別紙.docx.rag.md": "<!-- chunk:d1 -->\n別紙の本文 TAX-RATE。\n"}


def _src(doc_id: str, line=1, text="本文", ext=".md", **kw) -> dict:
    return {"doc_id": doc_id, "line": line, "text": text, "ext": ext, **kw}


def _rg(query: str, **kw) -> dict:
    return {"tool": "ripgrep_search", "args": {"query": query, **kw.pop("args", {})}, **kw}


def _es(query: str = "TAX-RATE", **kw) -> dict:
    return {"tool": "es_search", "args": {"query": query, **kw.pop("args", {})}, **kw}


_POP = {"pop": True}
_DEEP_DOC = "/".join(["sysA", "深い階層のフォルダ" * 9, "続きの階層のフォルダ" * 8, "資料の名前" * 16 + ".md"])
_LONG_SECTION = "# 長い節\n" + "".join(f"前置きの行 {i} です。\n" for i in range(120)) + "ここで NEEDLE-X を使う。\n"
_SECRET_LINE = "接続 password=hunter2 で NEEDLE-S を呼ぶ。\n"
_ES_UP = {"meta": {}}
_EMBED = {"meta": "embed", "bm25": [
    ["h1", 9.0, _src("sysA/docs/料金設計.md", 7, "税率 TAX-RATE を掛ける。"), {"text": ["税率 <em>TAX-RATE</em>"]}],
    ["h2", 5.0, _src("sysB/docs/運用手順.md", 3, "夜間バッチで TAX-RATE を読み込む。")]],
    "knn": [
    ["h3", 0.9, _src("sysC/仕様書.docx", 2, "表の行", ".docx", chunk_id="c1", parent_id="p1",
                     row_group={"chunk_ids": ["c1", "c2"], "locator": {"sheet": "一覧", "cell_range": "A1:C3"}},
                     vector_text="表の行のまとまり",
                     row_group_identifier_rows=[{"chunk_id": "c2", "values": ["CALCFEE"]}])],
    ["h1", 0.8, _src("sysA/docs/料金設計.md", 7, "税率 TAX-RATE を掛ける。")],
    ["h4", 0.7, _src("sysA/src/calc.cbl", 1, "意味だけで近い行", ".cbl")]],
    "kw": [["h4", {"text": ["<em>x</em>"]}]],
    "exact": [["h4", 1.0, _src("sysA/src/calc.cbl", 2, "PROGRAM-ID. CALCFEE.", ".cbl")]],
    "parent": ["c1", "c2"]}

CASES: dict[str, dict] = {
    # ---- 入口 ----
    "unknown_tool": {"files": BASE, "calls": [{"tool": "rm_rf", "args": {}}, {"tool": "rm_rf", "args": None}]},
    "read_tool_past_deadline": {"files": BASE, "calls": [
        {"tool": t, "args": {"doc_id": "sysA/docs/料金設計.md"}, "kw": {"deadline": PAST}}
        for t in ("read_doc", "file_head", "xlsx_sheets", "compare_documents", "pdf_page_image")]},
    "read_tool_excluded_doc": {"files": BASE, "rules": [{"path": "sysA/docs", "kind": "exclude"}], "calls": [
        {"tool": "read_doc", "args": {"doc_id": "sysA/docs/料金設計.md"}},
        {"tool": "read_around", "args": {"doc_id": "sysA/docs/料金設計.md", "line": 2}},
        {"tool": "compare_documents", "args": {"left_doc_id": "sysB/docs/運用手順.md",
                                               "right_doc_id": "sysA/docs/料金設計.md"}},
        {"tool": "read_doc", "args": {"doc_id": "sysB/docs/運用手順.md", "start_line": 1}},
        _rg("TAX-RATE")]},
    "rules_unavailable": {"files": BASE, "rules": "unavailable", "calls": [_rg("TAX-RATE")]},
    "read_missing_same_folder": {
        "files": {**BASE, "sysA/docs/内部.md": "内部\n", "sysA/docs/id_rsa_memo.md": "鍵\n"},
        "rules": [{"path": "sysA/docs/内部.md", "kind": "exclude"}], "calls": [
            {"tool": "read_doc", "args": {"doc_id": "sysA/docs/無い.md"}},
            {"tool": "file_head", "args": {"doc_id": "sysA/src/無い.cbl"}},
            {"tool": "xlsx_sheets", "args": {"doc_id": "sysA/docs/無い.xlsx"}},
            {"tool": "read_doc", "args": {"doc_id": "sysA/新しい/無い.md"}},
            {"tool": "file_head", "args": {"doc_id": "sysA/docs/secret.env"}},
            {"tool": "read_doc", "args": {"doc_id": "sysA/docs/内部.md"}},
            {"tool": "file_head", "args": {"doc_id": "sysB/docs/無い.md"}, "scope": ["sysA"]},
            {"tool": "read_doc", "args": {"doc_id": "sysA/docs/無い.md"}, "scope": ["sysA/src"]}]},
    "listing_tools": {"files": BASE, "calls": [
        {"tool": "list_docs", "args": {}}, {"tool": "list_docs", "args": {"path_prefix": "sysA", "limit": 1}},
        {"tool": "name_lookup", "args": {"name": "料金"}}, {"tool": "glob_search", "args": {"pattern": "**/*.md"}},
        {"tool": "folder_tree", "args": {}}, {"tool": "folder_tree", "args": {"path": "sysA"}, "scope": ["sysA"]}]},
    # ---- ripgrep_search ----
    "rg_basic": {"files": BASE, "calls": [_rg("TAX-RATE"), _POP, _rg("  TAX-RATE  "), _rg("見つからない語"), _rg("")]},
    "rg_layer_and_scope": {"files": BASE, "calls": [
        _rg("TAX-RATE", kw={"layer": "code"}), _rg("TAX-RATE", kw={"layer": "docs"}),
        _rg("TAX-RATE", scope=["sysB"]), _rg("TAX-RATE", scope=["sysA/docs", " sysA/docs/ ", ""])]},
    "rg_offset_paging": {"files": {f"p/doc{i:02d}.md": f"# 見出し{i}\nPAGE-TERM {i}\n" for i in range(7)}, "calls": [
        _rg("PAGE-TERM", kw={"max_hits": 3}), _POP,
        _rg("PAGE-TERM", args={"offset": 3}, kw={"max_hits": 3}), _POP,
        _rg("PAGE-TERM", args={"offset": "x"}, kw={"max_hits": 3}),
        _rg("PAGE-TERM", args={"offset": -5}, kw={"max_hits": 3}),
        _rg("PAGE-TERM", args={"offset": 6}, kw={"max_hits": 3}), _POP,
        _rg("PAGE-TERM", args={"offset": 998}, kw={"max_hits": 5}),
        _rg("PAGE-TERM", args={"offset": 997}, kw={"max_hits": 2}),
        _rg("PAGE-TERM", args={"offset": 1000}), _rg("PAGE-TERM", args={"offset": 5000}), _POP]},
    "rg_hit_text_budget": {"files": {"x/長文.md": _LONG_SECTION, "x/短文.md": "# 短い\nNEEDLE-X だけ。\n"}, "calls": [
        _rg("NEEDLE-X"), _rg("NEEDLE-X", kw={"tool_result_max_bytes": 1500}),
        _rg("NEEDLE-X", kw={"tool_result_max_bytes": 600}), _rg("NEEDLE-X", kw={"tool_result_max_bytes": 1})]},
    "rg_quote_from_far_match": {"files": {"x/遠い.md": "# 遠い節\n" + "あ" * 700 + "\nFAR-TERM はここ。\n"},
                                "calls": [_rg("FAR-TERM"), _rg("far-term")]},
    "rg_redacted_hit": {"files": {"x/接続.md": "# 接続\n" + _SECRET_LINE,
                                  "x/鍵.md": "# 鍵\n-----BEGIN RSA PRIVATE KEY-----\nMIIEow NEEDLE-S\n"},
                        "calls": [_rg("NEEDLE-S")]},
    "rg_encoding_caution": {"files": {"x/化け.txt": "NEEDLE-E 正しい行\n".encode("utf-8") + b"\xff\xfe\x81 broken\n" * 3
                                      + "続きの行\n".encode("utf-8") * 30},
                            "calls": [_rg("NEEDLE-E"), {"tool": "read_doc", "args": {"doc_id": "x/化け.txt"}}]},
    "rg_section_cap": {"files": {"x/巨大節.md": "# 一つの節\n" + ("長い本文の行です。" * 20 + "\n") * 400 + "SEC-TERM\n"},
                       "calls": [_rg("SEC-TERM"), _rg("SEC-TERM", kw={"tool_result_max_bytes": 4096})]},
    "rg_truncated_docs": {"files": {f"big/f{i:02d}.txt": "x" * 10 + "\n" + ("y" * 3_000_000) + "\nBIGTERM\n"
                                    for i in range(22)},
                          "calls": [_rg("BIGTERM")]},
    "rg_line_overflow": {"files": {"big/one.txt": "OVF-TERM " + "z" * (2 * 1024 * 1024 + 10) + "\n"},
                         "calls": [_rg("OVF-TERM", kw={"tool_result_max_bytes": 2048})]},
    "rg_unreadable": {"files": {**BASE, "locked/秘密でない.md": "TAX-RATE ロック\n"}, "chmod": {"locked/秘密でない.md": 0},
                      "calls": [_rg("TAX-RATE")]},
    "rg_deadline_partial": {"files": BASE, "clock": {"jump_after": 11}, "calls": [
        _rg("TAX-RATE", kw={"deadline": 2000.0, "partial_on_deadline": True}), _POP]},
    "rg_deadline_raise": {"files": BASE, "clock": {"jump_after": 1}, "calls": [
        _rg("TAX-RATE", kw={"deadline": 2000.0}), _rg("TAX-RATE", kw={"deadline": PAST})]},
    # ---- es_search ----
    "es_down": {"files": BASE, "es": {"down": True}, "calls": [_es(), _POP, _es(args={"exact": "CALCFEE"})]},
    "es_prefix_errors": {"files": BASE, "es": _ES_UP, "calls": [
        _es(args={"path_prefix": "../x"}), _es(args={"path_prefix": "/abs"}), _es(args={"path_prefix": "a\\b"}),
        _es(args={"path_prefix": "/"}), _es(args={"path_prefix": "sysB"}, scope=["sysA"]),
        _es(args={"path_prefix": "sysA/docs"}, scope=["sysA"]), _es(args={"path_prefix": "sysA"}, scope=["sysA/docs"]),
        _es(args={"path_prefix": "sysA"}), _es(args={"path_prefix": "  "})]},
    "es_deadline_past": {"files": BASE, "es": _ES_UP, "calls": [_es(kw={"deadline": PAST})]},
    "es_modes_no_embedding": {"files": BASE, "es": {"meta": {}, "bm25": [
        ["h1", 3.0, _src("sysA/docs/料金設計.md", 7, "税率 TAX-RATE を掛ける。")]]}, "calls": [
        _es(), _POP, _es(args={"mode": "hybrid"}), _es(args={"mode": " KEYWORD "}), _POP,
        _es(args={"mode": "vector"}), _es(args={"mode": "bogus"}), _es(args={"mode": "keyword"}, kw={"layer": "docs"}),
        _es(""), _POP]},
    "es_hits_filtering": {"files": BASE, "es": {"meta": {}, "bm25": [
        ["h1", 9.0, _src("sysA/docs/料金設計.md", 7, "税率 TAX-RATE を掛ける。")],
        ["h2", 8.0, _src("消えた/資料.md", 1, "古い索引の TAX-RATE")],
        ["h3", 7.0, _src("sysA/docs/secret.env", 1, "TAX-RATE=1", ".env")],
        ["h4", 6.0, _src(None, 1, "doc_id なし")],
        ["h5", 5.0, {"doc_id": "sysB/docs/運用手順.md", "text": "夜間バッチで TAX-RATE", "ext": ".md"},
         {"text": ["夜間バッチで <em>TAX-RATE</em>"], "labels": ["運用"]}],
        ["h6", 4.0, _src("sysA/src/calc.cbl", 3, _CBL, ".cbl", locator={"sheet": "表1", "cell_range": "A1:B2"})],
    ]}, "calls": [_es(kw={"layer": "keyword_ignored"}), _POP, _es(kw={"max_hits": 3}), _POP, _es(kw={"max_hits": 6}),
                  _es(kw={"max_hits": 7})]},
    "es_long_hit_clip": {"files": BASE, "es": {"meta": {}, "bm25": [
        ["h1", 2.0, _src("sysA/docs/料金設計.md", 3, "前置き。" * 400 + "最後に TAX-RATE。")],
        ["h2", 1.5, _src("sysB/docs/運用手順.md", 1, "語の無い長い本文。" * 300)],
        ["h3", 1.0, _src("sysA/src/calc.cbl", None, "行なし TAX-RATE " + "埋め草" * 300, ".cbl")],
        ["h4", 0.5, {"doc_id": "sysA/docs/料金設計.md", "line": 5, "text": "全文" * 900, "ext": ".md"},
         {"text": ["断片 <em>TAX-RATE</em> " + "の続き" * 300]}],
    ]}, "calls": [_es(kw={"tool_result_max_bytes": 3000}), _es(kw={"tool_result_max_bytes": 1})]},
    "es_embedding_hybrid": {"files": RAG_FILES, "rag": RAG_DERIVED, "embed": "ok", "es": _EMBED, "calls": [
        _es(), _POP, _es(args={"mode": "vector"}), _POP, _es(args={"exact": ["CALCFEE", " CALCFEE ", 5, ""]}),
        _es("", args={"exact": "CALCFEE"}), _POP, _es(args={"mode": "vector", "exact": "CALCFEE"})]},
    "es_embedding_degrades": {"files": BASE, "embed": "fail", "es": _EMBED, "calls": [
        _es(), _es(args={"mode": "hybrid"}), _es(args={"mode": "vector"})]},
    "es_vector_feature_mismatch": {"files": BASE, "embed": "ok", "es": {"meta": {"embed_provider": "other"}, "bm25": [
        ["h1", 3.0, _src("sysA/docs/料金設計.md", 7, "税率 TAX-RATE")]]}, "calls": [
        _es(), _es(args={"mode": "hybrid"}), _es(args={"mode": "vector"})]},
    "es_query_failures": {"files": BASE, "embed": "ok", "es": {**_EMBED, "fail": {"knn": "http:500", "kw": "http:500"}}, "calls": [
        _es(), _es(args={"mode": "vector"}), _es(args={"mode": "hybrid"})]},
    "es_bm25_failure": {"files": BASE, "es": {"meta": {}, "fail": {"bm25": "http:400"}}, "calls": [
        _es(), _es(args={"mode": "keyword"}), _es("", args={"exact": "X1"})]},
    "es_parent_return": {"files": RAG_FILES, "rag": RAG_DERIVED, "es": {"meta": {}, "parent": ["c1", "c2", "c3"], "bm25": [
        ["k1", 5.0, _src("sysC/仕様書.docx", 2, "第1節 料金の算出 TAX-RATE を使う。", ".docx", chunk_id="c1",
                         parent_id="p1", locator={"page": 1})],
        ["k2", 4.0, _src("sysA/docs/料金設計.md", 7, "税率 TAX-RATE")],
        ["k3", 3.0, _src("sysC/仕様書.docx", 4, "第2節 端数の扱い。", ".docx", chunk_id="c2", parent_id="p1",
                         keyword_match=False)],
        ["k4", 2.0, _src("sysC/別紙.docx", 2, "別紙の本文 TAX-RATE。", ".docx", chunk_id="d1")],
    ]}, "calls": [_es(), _POP, _es(kw={"tool_result_max_bytes": 700}), _POP,
                  _es(kw={"tool_result_max_bytes": 1}), _POP]},
    "es_parent_unfetched": {"files": RAG_FILES, "rag": RAG_DERIVED, "es": {"meta": {}, "parent": [], "bm25": [
        ["k1", 5.0, _src("sysC/仕様書.docx", 2, "第1節 料金の算出 TAX-RATE を使う。", ".docx", chunk_id="c1",
                         parent_id="p1")],
        ["k9", 4.0, _src("sysC/仕様書.docx", 9, "取り込み時点の古い本文 TAX-RATE", ".docx", chunk_id="gone",
                         parent_id="p1")],
    ]}, "calls": [_es(), _es(kw={"layer": "docs"})]},
    "es_parent_missing_chunks": {"files": RAG_FILES, "rag": RAG_DERIVED, "es": {
        "meta": {}, "parent": ["c1", "c4", "zz"], "bm25": [
            ["k1", 5.0, _src("sysC/仕様書.docx", 2, "第1節 料金の算出 TAX-RATE を使う。", ".docx", chunk_id="c1",
                             parent_id="p1", matched_fields=["text", "labels"])],
            ["k2", 1.0, _src("sysC/仕様書.docx", 8, "第4節 付録。", ".docx", chunk_id="c4", parent_id="p2",
                             matched_fields=["labels", "region_context"])],
        ]}, "calls": [_es()]},
    "es_parent_excluded_doc": {"files": RAG_FILES, "rag": RAG_DERIVED,
                               "rules": [{"path": "sysC/仕様書.docx", "kind": "exclude"}],
                               "es": {"meta": {}, "parent": ["c1"], "bm25": [
                                   ["k1", 5.0, _src("sysC/仕様書.docx", 2, "第1節 TAX-RATE", ".docx", chunk_id="c1",
                                                    parent_id="p1")],
                                   ["k2", 4.0, _src("sysC/別紙.docx", 2, "別紙の本文 TAX-RATE。", ".docx", chunk_id="d1",
                                                    parent_id="q1")]]},
                               "calls": [_es()]},
    "es_future_deadline": {"files": BASE, "es": {"meta": {}, "bm25": [
        ["h1", 3.0, _src("sysA/docs/料金設計.md", 7, "税率 TAX-RATE")]]}, "calls": [_es(kw={"deadline": FUTURE})]},
    "es_parent_budget_after_legacy": {"files": RAG_FILES, "rag": {
        **RAG_DERIVED, "sysC/仕様書.docx.rag.md": "<!-- chunk:c1 -->\n第1節 TAX-RATE " + "親の本文。" * 145 + "\n"},
        "es": {"meta": {}, "parent": ["c1"], "bm25": [
            ["k1", 5.0, _src("sysA/docs/料金設計.md", 7, "税率 TAX-RATE " + "前の節の本文。" * 400)],
            ["k2", 4.0, _src("sysC/仕様書.docx", 2, "第1節 TAX-RATE", ".docx", chunk_id="c1", parent_id="p1")]]},
        "calls": [_es(kw={"tool_result_max_bytes": 3000}), _POP, _es(kw={"tool_result_max_bytes": 6000}), _POP]},
    "es_view_refit_rounds": {"files": {**BASE, _DEEP_DOC: "# 深い場所の資料\n本文\n"}, "es": {"meta": {}, "bm25": [
        [f"r{i}", 4.0 - i, _src(_DEEP_DOC, i + 1, "TAX-RATE " + "長い本文の続き。" * 500)] for i in range(4)]},
        "calls": [_es(kw={"tool_result_max_bytes": 5200}), _es(kw={"tool_result_max_bytes": 8000})]},
}
