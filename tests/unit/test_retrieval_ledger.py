"""取得の記録（道具の入口の `facts.got` → 資料ごとの「見つけた」「取得した」・範囲・記録の欠け）の契約。"""
from __future__ import annotations

import json
import os

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")
os.environ["SHERPA_MCP_WORLD"] = "v1"
os.environ.pop("SHERPA_MCP_SCOPE", None)

from sherpa import mcp_server as M  # noqa: E402
from sherpa import retrieval_ledger as R  # noqa: E402
from sherpa import tool_call_log as T  # noqa: E402

TURN = "turn-ledger"


def _calls(tmp_path, monkeypatch, calls):
    """道具の入口に (名前, 引数, 道具の結果) を順に通し、まとめた記録を返す。"""
    monkeypatch.setenv(T.ENV_DIR, str(tmp_path))
    monkeypatch.setenv("SHERPA_MCP_TURN_ID", TURN)
    monkeypatch.setenv("SHERPA_MCP_ATTEMPT_NO", "1")
    monkeypatch.setattr(M.mcp_context.DEFAULT, "call_log_writer", None)
    results = iter([c[2] for c in calls])
    monkeypatch.setattr(M.tool_dispatch, "run_tool", lambda *a, **kw: (next(results), set(), [], []))
    for name, args, _ in calls:
        M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    merged = T.merge_call_logs(tmp_path, TURN)
    T.assign_roles(merged, {1: [c[0] for c in calls]})
    return merged


def test_reads_and_hits_are_retrieved_with_ranges_and_listings_are_only_found(tmp_path, monkeypatch):
    merged = _calls(tmp_path, monkeypatch, [
        ("list_docs", {"path_prefix": "src"}, {"docs": [{"doc_id": "src/a.cbl"}, {"doc_id": "src/b.cbl"}], "count": 2}),
        ("ripgrep_search", {"query": "KEISAN"}, {"hits": [{"doc_id": "src/b.cbl", "line": 57, "text": "x"}]}),
        ("read_around", {"doc_id": "src/a.cbl", "line": 6, "window": 1},
         {"doc_id": "src/a.cbl", "text": "5:  MOVE ZERO.\n6:  PERFORM X.\n7:  STOP RUN."}),
        ("read_doc", {"doc_id": "src/a.cbl", "start_line": 20}, {"doc_id": "src/a.cbl", "start_line": 20, "end_line": 40,
                                                                "text": "本文"}),
        ("read_doc", {"doc_id": "src/c.cbl"}, {"error": "not_found"}),
    ])
    facts = [r.get("facts", {}).get("got") for r in merged.rows]
    assert facts[1] == [{"doc": "src/b.cbl", "r": "hit:57"}]
    assert facts[2] == [{"doc": "src/a.cbl", "r": "5-7"}] and facts[3] == [{"doc": "src/a.cbl", "r": "20-40"}]
    assert facts[0] is None and facts[4] is None   # 一覧と失敗した読み取りは中身が届いていない
    assert "本文" not in "".join(p.read_text(encoding="utf-8") for p in tmp_path.glob("calls-*.jsonl"))
    records, incomplete = R.records_from_calls(merged, trusted=True)
    ledger = R.build(records, incomplete)
    by = {d["doc"]: d for d in ledger["docs"]}
    assert ledger["record_complete"] is True
    assert by["src/a.cbl"]["tier"] == "retrieved" and by["src/a.cbl"]["read"] == [[5, 7], [20, 40]]
    assert by["src/b.cbl"]["tier"] == "retrieved" and by["src/b.cbl"]["read"] == [[57, 57]]
    assert by["src/a.cbl"]["via"] == ["tool"] and by["src/a.cbl"]["actors"] == ["parent"]
    assert "src/c.cbl" not in by


def test_listing_only_doc_stays_found(tmp_path, monkeypatch):
    merged = _calls(tmp_path, monkeypatch, [
        ("glob_search", {"pattern": "*.xlsx"}, {"paths": ["docs/x.xlsx"], "docs": [{"doc_id": "docs/x.xlsx"}]}),
        ("xlsx_sheets", {"doc_id": "docs/x.xlsx"}, {"sheets": [{"name": "S1", "max_row": 3, "max_col": 2}]}),
    ])
    ledger = R.build(*R.records_from_calls(merged, trusted=True))
    (doc,) = ledger["docs"]
    assert (doc["doc"], doc["tier"], doc["read"]) == ("docs/x.xlsx", "found", [])


def test_office_reader_keeps_the_location_not_lines(tmp_path, monkeypatch):
    merged = _calls(tmp_path, monkeypatch, [
        ("xlsx_range", {"doc_id": "docs/x.xlsx", "sheet": "S1"},
         {"doc_id": "docs/x.xlsx", "sheet": "S1", "range": "A1:B2", "rows": [["a", "b"]], "locator": "S1!A1:B2"}),
        ("pdf_page_ocr", {"doc_id": "docs/y.pdf", "page": 3}, {"doc_id": "docs/y.pdf", "page": 3, "line_count": 0}),
    ])
    ledger = R.build(*R.records_from_calls(merged, trusted=True))
    by = {d["doc"]: d for d in ledger["docs"]}
    assert by["docs/x.xlsx"]["tier"] == "retrieved" and by["docs/x.xlsx"]["loc"] == ["S1!A1:B2"]
    assert "docs/y.pdf" not in by   # 文字が 1 行も届いていないページは取得に数えない（引数の名前から「見つけた」も作らない）


def test_hits_over_the_cap_make_the_record_incomplete(tmp_path, monkeypatch):
    hits = [{"doc_id": f"src/m{i:03d}.cbl", "line": 1, "text": "x"} for i in range(R.GOT_MAX + 3)]
    merged = _calls(tmp_path, monkeypatch, [("ripgrep_search", {"query": "A"}, {"hits": hits})])
    (row,) = merged.rows
    assert len(row["facts"]["got"]) == R.GOT_MAX and row["facts"]["got_omitted"] == 3
    ledger = R.build(*R.records_from_calls(merged, trusted=True))
    assert ledger["record_complete"] is False and ledger["incomplete"] == [R.INCOMPLETE_GOT_OMITTED]


def test_missing_rows_or_an_untrusted_place_do_not_claim_a_complete_record(tmp_path, monkeypatch):
    merged = _calls(tmp_path, monkeypatch, [
        ("read_doc", {"doc_id": "src/a.cbl"}, {"doc_id": "src/a.cbl", "start_line": 1, "end_line": 9, "text": "x"})])
    merged.seq_gaps = 1
    assert R.build(*R.records_from_calls(merged, trusted=True))["incomplete"] == [R.INCOMPLETE_TOOL]
    records, incomplete = R.records_from_calls(merged, trusted=False)
    assert records == [] and incomplete == [R.INCOMPLETE_UNTRUSTED]
    assert R.build(*R.records_from_calls(None, trusted=True))["record_complete"] is False


def test_got_survives_the_1mb_shrink(tmp_path):
    w = T.CallLogWriter(tmp_path, pid=9, turn=TURN, flush_at_exit=False)
    base = {"v": 1, "turn": TURN, "conv": None, "attempt": 1, "proc": 9, "tool": "read_doc", "status": "ok", "ms": 1}
    assert w.append({**base, "seq": 1, "call_id": "9:1", "ts": 1.0, "args": {"doc": "x" * (T.DETAIL_BYTES_CAP + 10)}})
    facts = {"read": ["a.md"], "got": [{"doc": "a.md", "r": "3-9"}]}
    assert w.append({**base, "seq": 2, "call_id": "9:2", "ts": 2.0, "docs": [{"doc": "a.md"}], "facts": facts})
    row = T.merge_call_logs(tmp_path, TURN).rows[1]
    assert row["detail_dropped"] is True and "docs" not in row and row["facts"] == facts
    ledger = R.build(*R.records_from_calls(T.merge_call_logs(tmp_path, TURN), trusted=True))
    assert ledger["docs"][0]["read"] == [[3, 9]]


# ===== 敵対レビュー 1 巡目の是正 =====

def test_ocr_plain_text_read_is_recorded_under_the_original(tmp_path, monkeypatch):
    merged = _calls(tmp_path, monkeypatch, [
        ("read_doc", {"doc_id": "docs/y.pdf.ocr.md"},
         {"doc_id": "docs/y.pdf.ocr.md", "start_line": 1, "end_line": 3, "text": "x"})])
    assert merged.rows[0]["facts"]["got"] == [{"doc": "docs/y.pdf", "r": "1-3"}]


def test_outline_without_headings_is_not_retrieved(tmp_path, monkeypatch):
    merged = _calls(tmp_path, monkeypatch, [
        ("doc_outline", {"doc_id": "src/a.cbl"}, {"doc_id": "src/a.cbl", "total_lines": 9, "count": 0, "headings": []}),
        ("read_doc", {"doc_id": "src/b.cbl"}, {"doc_id": "src/b.cbl", "start_line": 1, "end_line": 1, "text": ""})])
    assert all("got" not in (r.get("facts") or {}) for r in merged.rows)


# ===== 敵対レビュー 2 巡目の是正 =====

def test_compare_records_the_docs_the_result_compared_not_the_arguments(tmp_path, monkeypatch):
    result = {"status": "comparable", "diff": "x", "compare_conditions": {
        "left": {"doc_id": "docs/v1/a.md"}, "right": {"doc_id": "docs/v2/a.md"}}}
    merged = _calls(tmp_path, monkeypatch, [
        ("compare_documents", {"left_doc_id": "docs/v1/a.md", "right_doc_id": "docs/v9/a.md", "source_doc_id": "docs/x.md"}, result)])
    assert [g["doc"] for g in merged.rows[0]["facts"]["got"]] == ["docs/v1/a.md", "docs/v2/a.md"]


def test_page_image_alone_is_not_retrieved_content(tmp_path, monkeypatch):
    merged = _calls(tmp_path, monkeypatch, [
        ("pdf_page_image", {"doc_id": "docs/y.pdf", "page": 2},
         {"doc_id": "docs/y.pdf", "page": 2, "total_pages": 3, "path": "/tmp/p2.png"})])
    assert "got" not in (merged.rows[0].get("facts") or {})


# ===== 敵対レビュー 3 巡目の是正 =====

def test_hits_whose_text_was_cut_to_empty_are_not_retrieved(tmp_path, monkeypatch):
    merged = _calls(tmp_path, monkeypatch, [
        ("ripgrep_search", {"query": "本文"}, {"hits": [{"doc_id": "a.md", "line": 1, "text": ""},
                                                       {"doc_id": "b.md", "line": 2, "text": "本文"}]})])
    assert merged.rows[0]["facts"]["got"] == [{"doc": "b.md", "r": "hit:2"}]


# ===== 敵対レビュー 4 巡目（区切り 2 の 1 巡目）の是正 =====

def test_pdf_pages_without_text_are_not_retrieved(tmp_path, monkeypatch):
    blank = {"no": 1, "text": "", "no_text_layer": True}
    merged = _calls(tmp_path, monkeypatch, [
        ("pdf_pages", {"doc_id": "docs/y.pdf", "pages": "1"},
         {"doc_id": "docs/y.pdf", "pages": [blank], "locator": "pages[1]"}),
        ("pdf_pages", {"doc_id": "docs/z.pdf", "pages": "1-2"},
         {"doc_id": "docs/z.pdf", "pages": [blank, {"no": 2, "text": "本文"}], "locator": "pages[1,2]"})])
    assert "got" not in (merged.rows[0].get("facts") or {})
    assert merged.rows[1]["facts"]["got"] == [{"doc": "docs/z.pdf", "loc": "p.2"}]


def test_es_hit_records_the_doc_without_lines(tmp_path, monkeypatch):
    merged = _calls(tmp_path, monkeypatch, [
        ("es_search", {"query": "x"}, {"hits": [{"doc_id": "a.md", "line": 100, "match_line": 130, "text": "一致の周辺"}]})])
    assert merged.rows[0]["facts"]["got"] == [{"doc": "a.md"}]   # 全文検索の当たりは断片なので行を記録しない


# ===== 敵対レビュー 5 巡目（区切り 2 の 2 巡目）の是正 =====

def test_reads_of_blank_lines_with_only_line_numbers_are_not_retrieved(tmp_path, monkeypatch):
    merged = _calls(tmp_path, monkeypatch, [
        ("read_around", {"doc_id": "src/a.cbl", "line": 2}, {"doc_id": "src/a.cbl", "text": "1: \n2: \n3:  "}),
        ("read_doc", {"doc_id": "src/b.cbl"}, {"doc_id": "src/b.cbl", "start_line": 1, "end_line": 2, "text": "1: \n2: "})])
    assert all("got" not in (r.get("facts") or {}) for r in merged.rows)


def test_compare_with_an_empty_diff_is_not_retrieved(tmp_path, monkeypatch):
    result = {"status": "comparable", "diff": "", "compare_conditions": {
        "left": {"doc_id": "docs/a.md"}, "right": {"doc_id": "docs/a.md"}}}
    merged = _calls(tmp_path, monkeypatch, [("compare_documents", {"left_doc_id": "docs/a.md", "right_doc_id": "docs/a.md"}, result)])
    assert "got" not in (merged.rows[0].get("facts") or {})


# ===== feat/citation-record の 1 巡目の是正 =====

def test_got_has_its_own_budget_and_does_not_push_existing_docs_out(tmp_path, monkeypatch):
    w = T.CallLogWriter(tmp_path, pid=9, turn=TURN, flush_at_exit=False)
    base = {"v": 1, "turn": TURN, "conv": None, "attempt": 1, "proc": 9, "tool": "ripgrep_search", "status": "ok", "ms": 1}
    w._bytes = T.DETAIL_BYTES_CAP - 2000
    big_got = [{"doc": f"src/{i:04d}.cbl", "r": f"hit:{i + 1}"} for i in range(50)] * 4
    assert w.append({**base, "seq": 1, "call_id": "9:1", "ts": 1.0, "facts": {"got": big_got}})
    assert w.append({**base, "seq": 2, "call_id": "9:2", "ts": 2.0, "tool": "read_doc", "docs": [{"doc": "a.md", "range": "3-9"}]})
    rows = T.merge_call_logs(tmp_path, TURN).rows
    assert rows[1].get("docs") == [{"doc": "a.md", "range": "3-9"}] and "detail_dropped" not in rows[1]
    monkeypatch.setattr(T, "GOT_BYTES_CAP", 100)
    w2 = T.CallLogWriter(tmp_path / "b", pid=8, turn=TURN, flush_at_exit=False)
    assert w2.append({**base, "proc": 8, "seq": 1, "call_id": "8:1", "ts": 1.0, "facts": {"read": ["a.md"], "got": big_got}})
    (row,) = T.merge_call_logs(tmp_path / "b", TURN).rows
    assert "got" not in row["facts"] and row["facts"]["got_omitted"] == len(big_got) and row["facts"]["read"] == ["a.md"]


# ===== feat/citation-record の 2 巡目の是正 =====

def test_existing_budget_counts_the_row_without_got_or_its_omitted_count(tmp_path):
    w = T.CallLogWriter(tmp_path, pid=9, turn=TURN, flush_at_exit=False)
    base = {"v": 1, "turn": TURN, "conv": None, "attempt": 1, "proc": 9, "tool": "read_doc", "status": "ok", "ms": 1}
    first = {**base, "seq": 1, "call_id": "9:1", "ts": 1.0, "facts": {"read": ["a.md"]}}
    plain_len = len((json.dumps(first, ensure_ascii=False) + "\n").encode("utf-8"))
    w._bytes = T.DETAIL_BYTES_CAP - plain_len - 5
    assert w.append({**first, "facts": {"read": ["a.md"], "got": [{"doc": "a.md", "r": "1-3"}]}})
    assert w._bytes == T.DETAIL_BYTES_CAP - 5
    assert w.append({**base, "seq": 2, "call_id": "9:2", "ts": 2.0, "docs": [{"doc": "b.md", "range": "3-9"}]})
    assert T.merge_call_logs(tmp_path, TURN).rows[1].get("docs") == [{"doc": "b.md", "range": "3-9"}]


# ===== feat/citation-record の 3 巡目の是正 =====

def test_word_with_only_empty_paragraphs_is_not_retrieved(tmp_path, monkeypatch):
    empty = {"doc_id": "docs/w.docx", "paragraphs": [{"i": 0, "text": "", "style": "Normal"}], "tables": [],
             "locator": "paragraphs[0-0]"}
    merged = _calls(tmp_path, monkeypatch, [("docx_paragraphs", {"doc_id": "docs/w.docx"}, empty)])
    assert "got" not in (merged.rows[0].get("facts") or {})


# ===== 区切り 2 の 2 巡目の是正（迷えば記録しない・道具ごとの 1 つの表） =====

def test_cut_results_record_no_lines_and_a_cut_diff_reads_neither_side(tmp_path, monkeypatch):
    merged = _calls(tmp_path, monkeypatch, [
        ("ripgrep_search", {"query": "A"}, {"hits": [{"doc_id": "a.md", "line": 3, "text": "途中まで", "section_truncated": True},
                                                     {"doc_id": "b.md", "line": 5, "text": "全部"}], "text_truncated": True}),
        ("compare_documents", {"left_doc_id": "l.md", "right_doc_id": "r.md"},
         {"status": "comparable", "diff": "-削除の行", "byte_clipped": True,
          "compare_conditions": {"left": {"doc_id": "l.md"}, "right": {"doc_id": "r.md"}}}),
    ])
    assert merged.rows[0]["facts"]["got"] == [{"doc": "a.md"}, {"doc": "b.md"}]   # 切り詰めがあれば資料だけ
    assert "got" not in (merged.rows[1].get("facts") or {})                      # 切れた差分は両側とも読んだに数えない


def test_listing_results_are_recorded_as_found(tmp_path, monkeypatch):
    merged = _calls(tmp_path, monkeypatch, [
        ("list_docs", {"path_prefix": "src"}, {"docs": [{"rel_path": "src/x.cbl"}], "count": 1}),
        ("glob_search", {"pattern": "*.cbl"}, {"paths": ["src/y.cbl"], "count": 1}),
    ])
    ledger = R.build(*R.records_from_calls(merged, trusted=True))
    assert {(d["doc"], d["tier"]) for d in ledger["docs"]} == {("src/x.cbl", "found"), ("src/y.cbl", "found")}


# ===== 区切り 2 の 3 巡目の是正（資料の識別は doc_key だけ・切り詰めた名前を使わない） =====

_LONG = "d" * 230 + "/仕様.md"   # 記録の表示用の切り詰め（200 文字）より長い名前


def test_search_names_are_not_identified_by_clipped_docs(tmp_path, monkeypatch):
    merged = _calls(tmp_path, monkeypatch, [
        ("ripgrep_search", {"query": "x"}, {"hits": [{"doc_id": _LONG + ".bak.md", "line": 1, "text": "本文"}]})])
    ledger = R.build(*R.records_from_calls(merged, trusted=True))
    assert [d["doc"] for d in ledger["docs"]] == [_LONG + ".bak.md"]   # 切り詰めた名前が別の資料として入らない


def test_read_name_is_normalized_like_the_marks(tmp_path, monkeypatch):
    merged = _calls(tmp_path, monkeypatch, [
        ("read_doc", {"doc_id": "./src/a.py"}, {"doc_id": "./src/a.py", "start_line": 1, "end_line": 3, "text": "1: x"})])
    assert merged.rows[0]["facts"]["got"] == [{"doc": "src/a.py", "r": "1-3"}]


# ===== 区切り 3 の 1 巡目の是正 =====

def test_ocr_name_is_mapped_only_by_tools_that_open_ocr_text_and_compare_records_only_result_docs(tmp_path, monkeypatch):
    merged = _calls(tmp_path, monkeypatch, [
        ("file_head", {"doc_id": "docs/a.pdf.ocr.md"}, {"doc_id": "docs/a.pdf.ocr.md", "text": "一行目\n", "locator": "head"}),
        ("compare_documents", {"left_doc_id": "docs/x.md", "right_doc_id": "docs/ignored.md", "source_doc_id": "docs/x.md"},
         {"status": "comparable", "diff": "", "compare_conditions": {"left": {"doc_id": "docs/v1/a.md"},
                                                                      "right": {"doc_id": "docs/v2/a.md"}}}),
    ])
    assert merged.rows[0]["facts"]["got"][0]["doc"] == "docs/a.pdf.ocr.md"   # OCR の平文を開かない道具は名前を変えない
    records, _inc = R.records_from_calls(merged, trusted=True)
    assert {(r["doc"], r["kind"]) for r in records if r["tool"] == "compare_documents"} == {
        ("docs/v1/a.md", "found"), ("docs/v2/a.md", "found")}               # 引数の名前は記録しない


# ===== 区切り 3 の 2 巡目の是正 =====

def test_listing_records_docs_added_after_ingest_as_found():
    extra = [{"rel_path": "src/new.py"}, {"rel_path": "src/a.py"}]
    assert R.found_facts("list_docs", {"docs": [{"rel_path": "src/a.py"}], "after_ingest": extra}) == (["src/a.py", "src/new.py"], 0)
    assert R.found_facts("glob_search", {"paths": [], "after_ingest": extra[:1]}) == (["src/new.py"], 0)


def test_search_names_left_without_their_hits_are_found(tmp_path, monkeypatch):
    """縮めた ripgrep の結果で、本文の当たりが削れて名前だけ残った資料は「見つけた」に入る。"""
    merged = _calls(tmp_path, monkeypatch, [
        ("ripgrep_search", {"query": "x"}, {
            "matched_docs": [{"doc_id": "src/a.cbl", "hit_count": 1}, {"doc_id": "src/b.cbl", "hit_count": 3}],
            "hits": [{"doc_id": "src/a.cbl", "line": 7, "text": "本文"}]})])
    ledger = R.build(*R.records_from_calls(merged, trusted=True))
    assert {(d["doc"], d["tier"]) for d in ledger["docs"]} == {("src/a.cbl", "retrieved"), ("src/b.cbl", "found")}
