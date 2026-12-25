"""実資料を選ばず、MCP が返した見本の内容を検査する。"""
from pathlib import Path

import pytest
from test_connectivity_tools import fake

from sherpa import ops_checks


@pytest.mark.parametrize("fault", [None, "list", "heading", "body", "hang"])
def test_read_only_temporary_sample(fake, fault):
    rows = ops_checks.select_items(["mcp.sample_read"])
    assert rows[0]["temporary_write"] and not rows[0]["may_charge"]
    results = fake.cfg["results"]
    results["list_docs"] = {"body": {"docs": [{"rel_path": "else.md" if fault == "list" else "sample.md"}]}}
    results["doc_outline"] = {"body": {"doc_id": "sample.md", "headings": [
        {"title": "別の見出し" if fault == "heading" else "発送の手順"}]}}
    results["read_doc"] = {"body": {"doc_id": "sample.md", "text": "別の本文" if fault == "body" else "出荷日の翌日に通知します。"}}
    if fault == "hang":
        fake.cfg["mode"] = "hang"
    row, = ops_checks.checked_rows("mcp", rows, False, "admin", {}, {})
    assert row["status"] == ("ng" if fault else "ok")
    assert fake.opened[0].closed
    assert not Path(fake.cfg["env"]["SHERPA_MCP_WORLD_ROOT"]).exists()
    assert fake.calls() == ([] if fault == "hang" else ["list_docs"] if fault == "list" else ["list_docs", "doc_outline", "read_doc"])


@pytest.mark.parametrize("flag", ["walk_incomplete", "truncated"])
def test_incomplete_list_does_not_pass(fake, flag):
    fake.cfg["results"]["list_docs"] = {"body": {"docs": [{"rel_path": "sample.md"}], flag: True}}
    row, = ops_checks.checked_rows("mcp", ops_checks.select_items(["mcp.sample_read"]), False, "admin", {}, {})
    assert row["status"] == "incomplete"
    assert fake.calls() == ["list_docs"]
