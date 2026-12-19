"""運用調査で共有する経路と管理者用の資料番号。"""
import json

from sherpa.trace_route import evidence, mapping


def test_candidates_reads_references_and_errors_stay_distinct():
    calls = {"missing": 0, "route": [
        {"tool": "es_search", "status": "ok", "query": "private query", "docs": [
            {"doc": "app/a.py", "rank": 1, "via": "keyword"}, {"doc": "app/b.py", "rank": 2}]},
        {"tool": "read_doc", "status": "error", "error": "private", "docs": [{"doc": "app/a.py"}]},
        {"tool": "read_doc", "status": "truncated", "docs": [{"doc": "app/b.py", "range": "3-8"}]},
    ]}
    answer = {"referenced_docs": [{"path": "app/b.py", "ranges": [[3, 8]]}], "body": "private answer",
              "citations": {"marks": [{"doc": "app/b.py", "state": "doc_read", "source": "claim"}]}}
    report = evidence(calls, answer)
    assert mapping(calls, answer) == {"D1": "app/b.py", "D2": "app/a.py"}
    b, a = report["documents"]
    assert b["opened"] and b["referenced"] and b["ranges"] == [[3, 8]] and b["ranks"] == [2]
    assert a["found"] and a["opened"] is False and not a["referenced"]
    assert report["partial"] and report["route"][1]["status"] == "error"
    assert all(s not in json.dumps(report) for s in ("private", "app/"))


def test_missing_details_are_not_evidence_of_unopened_document():
    calls = {"missing": 2, "route": [], "found": [{"doc": "a.md", "opened": False}]}
    assert evidence(calls, {})["documents"][0]["opened"] is None
    assert not evidence(None, {})["available"]


def test_only_numbered_documents_and_closed_values_reach_assistant():
    names = [".env", "/outside", "a/../file", "users/u/workspace/doc", "C:/secret.txt", "workspace/a"]
    rows = [{"doc": p} for p in names] + [{"doc": "app/a", "range": "private", "via": "private"}]
    calls = {"missing": 0, "route": [
        {"tool": "personal_read", "docs": [{"doc": "private"}]},
        {"tool": "private", "status": "private"},
        {"tool": "read_doc", "docs": rows, "item": "private", "range": "private", "mode": "private"},
    ]}
    assert mapping(calls, {}) == {"D1": "app/a"}
    assert "private" not in json.dumps(evidence(calls, {}))


def test_long_records_report_omissions():
    calls = {"route": [{"tool": "read_doc", "status": "ok", "docs": [{"doc": f"a/{i}"}]}
                       for i in range(200)], "missing": 0}
    result = evidence(calls, {})
    assert len(json.dumps(result)) < 8000 and result["partial"]


def test_reading_two_files_does_not_make_both_sources():
    answer = {"referenced_docs": [{"path": name, "ranges": [[1, 2]]} for name in ("a.md", "b.md")],
              "citations": {"marks": [{"doc": "a.md", "state": "doc_read", "source": "claim"}]}}
    a, b = evidence(None, answer)["documents"]
    assert a["group"] == "回答の根拠" and a["referenced"]
    assert b["group"] == "その他の参考資料" and b["opened"] and not b["referenced"]
