"""管理画面の資料別表示。DB とファイルの境界だけを架空の記録に置き換える。"""
from contextlib import nullcontext
from copy import deepcopy
from unittest.mock import Mock

import pytest
from fastapi import HTTPException, Response

from sherpa import path_rules
from sherpa.routers import admin_answers, ops_trace


@pytest.fixture
def saved(monkeypatch):
    row = {"world": "demo", "search_truncated": False, "call_log_missing": False,
           "opened_unknown": False, "record": None, "found_docs": [{"path": "app/a.py"}]}
    conn = Mock()
    conn.execute.return_value.fetchone.side_effect = lambda: deepcopy(row)
    monkeypatch.setattr(ops_trace, "_connect", lambda: nullcontext(conn))
    monkeypatch.setattr(ops_trace.worlds, "accessible_world_ids", lambda actor: actor["allowed"])
    rules = path_rules.Rules([path_rules.Rule("excluded", path_rules.KIND_EXCLUDE)])
    monkeypatch.setattr(path_rules, "rules_for", lambda world: rules)
    monkeypatch.setattr(ops_trace.doc_reach, "doc_reachable", lambda path, world: path != "gone.py")
    return row


def test_old_answer_and_inaccessible_world(saved):
    actor = {"allowed": ["demo"]}
    view = ops_trace.answer_view(1, actor)
    assert not view["available"] and view["documents"][0]["opened"] is None
    assert ops_trace.answer_view(1, {"allowed": []}) == ops_trace._UNAVAILABLE
    saved.clear()
    assert ops_trace.answer_view(1, actor) == ops_trace._UNAVAILABLE


def test_detail_does_not_send_paths_or_ledger_to_assistant(saved):
    actor = {"allowed": ["demo"]}
    saved["record"] = {"plan": "## 母集団\n- [x] a · 調査 · private · 要:source\n  - source: app/a.py:1",
                       "calls": {"missing": 0, "route": [
                           {"tool": "es_search", "status": "ok", "query": "private",
                            "docs": [{"doc": p} for p in ("app/a.py", "gone.py", "excluded/a.py", ".env")]},
                           {"tool": "read_doc", "status": "error", "docs": [{"doc": "gone.py"}]}]}}
    ref = {"source": "route", "id": 1}
    observed = ops_trace.observe(1, actor, ref, None)
    assert "ledger" not in str(observed) and "app/" not in str(observed)
    ops_trace.decorate([{"references": [ref]}], actor)
    view = ref["view"]
    a, gone, excluded = view["documents"]
    assert a["ledger"] and not a["referenced"] and not a["opened"]
    assert gone["failed"] and "path" not in gone and "path" not in excluded
    assert all(name not in str(view) for name in ("gone.py", "excluded/", ".env", "private"))
    assert view == ops_trace.answer_view(1, actor)


def test_failure_and_success_can_coexist_with_missing_log(saved):
    saved.update(call_log_missing=True, record={"items": {"a": {"evidence": [{"path": "app/a.py"}]}}},
                 citations={"docs": [{"doc": "app/a.py", "content_kind": "read", "tier": "adopted",
                                      "read": [[4, 8]], "loc": ["private", "p.5"]}],
                            "read_results": [{"doc": "app/a.py", "failed": True}],
                            "marks": [{"doc": "app/a.py", "state": "doc_read", "source": "claim"}]})
    view = ops_trace.answer_view(1, {"allowed": None})
    doc, = view["documents"]
    assert view["partial"] and doc["opened"] and doc["failed"] and doc["referenced"] and doc["ledger"]
    assert doc["ranges"] == [[4, 8]] and doc["pages"] == [5] and "private" not in str(view)


def test_route_requires_admin_and_exact_id(saved, monkeypatch):
    actor = {"role": "member", "uid": "demo", "allowed": None}
    monkeypatch.setattr(admin_answers, "_current_user", lambda request: actor)
    audit = Mock()
    monkeypatch.setattr(admin_answers.store, "audit", audit)
    response = Response()
    with pytest.raises(HTTPException) as err:
        admin_answers.answers(None, response, fmt="route", query="A-1")
    assert err.value.status_code == 403
    actor["role"] = "admin"
    with pytest.raises(HTTPException) as err:
        admin_answers.answers(None, response, fmt="route", query="A-1 A-2")
    assert err.value.status_code == 422
    assert admin_answers.answers(None, response, fmt="route", query="A-1")["documents"]
    assert response.headers["Cache-Control"] == "no-store"
    audit.assert_called_once()
