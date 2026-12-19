"""出典の表示と調査記録に渡す分類。"""
from __future__ import annotations

import pytest

from sherpa import answer_shape, citation_marks, tool_call_log

pytestmark = pytest.mark.unit


def test_sources_distinguish_cited_snippet_from_search_read_mention_and_error():
    calls = tool_call_log.MergedCallLog()
    calls.rows = [
        {"proc": 1, "seq": 1, "tool": "ripgrep_search", "facts": {
            "got": [{"doc": "a.py", "r": "hit:8"}, {"doc": "b.py", "r": "hit:4"}]}},
        {"proc": 1, "seq": 2, "tool": "pdf_pages", "facts": {"got": [{"doc": "d.pdf", "loc": "p.2"}]}},
        {"proc": 1, "seq": 3, "tool": "xlsx_range", "facts": {"got": [{"doc": "e.xlsx", "loc": "注文!A1:C2"}]}},
        {"proc": 1, "seq": 4, "tool": "read_doc", "status": "error", "docs": [{"doc": "f.md"}]},
        {"proc": 1, "seq": 5, "tool": "pdf_page_image", "status": "ok",
         "docs": [{"doc": "g.pdf", "range": "ページ 3 の画像"}]},
    ]
    records, incomplete = citation_marks.RL.records_from_calls(calls, trusted=True)
    marks = [{"doc": p, "raw": p, "source": k} for p, k in
             (("a.py", "claim"), ("b.py", "inline"), ("c.py", "inline"))]
    cit = citation_marks.build(marks, records, incomplete)
    citation_marks.add_read_results(cit, calls)
    answer = {"citations": cit, "sources": [{"doc_id": p} for p in
              ("a.py", "b.py", "c.py", "d.pdf", "e.xlsx", "f.md", "g.pdf")]}
    public = answer_shape.drop_internal_answer({"answer": answer})["answer"]
    assert "citations" not in public
    rows = {r["path"]: r for r in public["source_rows"]}
    assert rows["a.py"]["group"] == "回答の根拠" and rows["a.py"]["positions"] == ["行8"]
    assert rows["b.py"]["group"] == "検索で見つかっただけ" and "一部" in rows["b.py"]["reason"]
    assert rows["c.py"]["group"] == "記録不足"
    assert rows["d.pdf"]["group"] == "その他の参考資料" and rows["d.pdf"]["positions"] == ["2 ページ"]
    assert rows["e.xlsx"]["positions"] == ["注文!A1:C2"]
    assert rows["f.md"]["group"] == "読み取れなかった資料"
    assert "画像" in rows["g.pdf"]["reason"] and rows["g.pdf"]["group"] != "回答の根拠"


def test_old_hits_and_failed_unverified_paths_do_not_claim_read_or_expose_name():
    answer = {"found_docs": [{"path":"hit.txt"}],
              "citations":{"read_results":[{"doc":"private/hidden.txt","failed":True}]}}
    rows = answer_shape.drop_internal_answer({"answer":answer})["answer"]["source_rows"]
    assert [r["group"] for r in rows] == ["記録不足", "読み取れなかった資料"]
    assert "hidden.txt" not in str(rows)


def test_multiple_citations_keep_both_positions_without_duplicating_the_document():
    quotes = [{"doc_id":"one.py","span":span,"quote":"example"} for span in [[2, 2], [8, 9], [2, 2]]]
    answer = {"data":{"citations":quotes}}
    row, = answer_shape.drop_internal_answer({"answer":answer})["answer"]["source_rows"]
    assert row["positions"] == ["行2", "行8-9"]
