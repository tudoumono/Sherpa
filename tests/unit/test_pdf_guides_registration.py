"""`pdf_bookmarks`・`pdf_thumbnails` を道具の一覧に出す形と、出典・台帳・呼び出しの記録・案内の文への載り方。"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")

from sherpa import codex_agents_md as A, mcp_server as M, tool_call_log  # noqa: E402
from sherpa.providers.codex import codex_attempt, turn_candidates  # noqa: E402

_PDF_TOOLS = ("pdf_pages", "pdf_bookmarks", "pdf_thumbnails", "pdf_page_image", "pdf_page_ocr")


@pytest.fixture(autouse=True)
def _world(monkeypatch):
    monkeypatch.setenv("SHERPA_MCP_WORLD", "v1")
    for name in ("SHERPA_MCP_SCOPE", "SHERPA_MCP_LAYER", "SHERPA_MCP_TOOLSET", "SHERPA_MCP_IMAGE_INPUT",
                 "SHERPA_MCP_CALL_LOG_DIR", "SHERPA_MCP_LEDGER_DIR"):
        monkeypatch.delenv(name, raising=False)


def _names() -> list[str]:
    return [t["name"] for t in M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]]


def _call(name: str, args: dict) -> dict:
    resp = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    return json.loads(resp["result"]["content"][0]["text"])


@pytest.mark.parametrize("env, shown", [
    ({}, ("pdf_pages", "pdf_bookmarks", "pdf_thumbnails", "pdf_page_image", "pdf_page_ocr")),
    ({"SHERPA_MCP_TOOLSET": "plan"}, ("pdf_pages", "pdf_bookmarks", "pdf_thumbnails", "pdf_page_image", "pdf_page_ocr")),
    ({"SHERPA_MCP_IMAGE_INPUT": "0"}, ("pdf_pages", "pdf_bookmarks", "pdf_page_ocr")),
    ({"SHERPA_MCP_LAYER": "code"}, ()), ({"SHERPA_MCP_TOOLSET": "plain"}, ()), ({"SHERPA_MCP_TOOLSET": "personal"}, ()),
])
def test_tools_are_listed_after_pdf_pages_in_the_guide_order(monkeypatch, env, shown, all_reader_kinds):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert tuple(n for n in _names() if n in _PDF_TOOLS) == shown


@pytest.mark.parametrize("env, refusal", [
    ({"SHERPA_MCP_TOOLSET": "plain"}, "unknown tool"), ({"SHERPA_MCP_TOOLSET": "personal"}, "unknown tool"),
    ({"SHERPA_MCP_LAYER": "code"}, "探す対象がソースに限定されています"),
])
def test_configurations_without_the_tools_refuse_them(monkeypatch, env, refusal):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    for name, args in (("pdf_bookmarks", {"doc_id": "a.pdf"}), ("pdf_thumbnails", {"doc_id": "a.pdf"})):
        assert refusal in _call(name, args)["error"]


def test_listed_documents_are_not_read_facts(tmp_path, monkeypatch):
    log_dir = tmp_path / "toolcalls"
    monkeypatch.setenv("SHERPA_MCP_CALL_LOG_DIR", str(log_dir))
    monkeypatch.setenv("SHERPA_MCP_TURN_ID", "t1")
    results = {
        "pdf_bookmarks": {"doc_id": "a.pdf", "total_pages": 30, "has_bookmarks": True, "count": 1,
                          "bookmarks": [{"level": 1, "title": "第 1 章", "page": 3}], "truncated": False},
        "pdf_thumbnails": {"doc_id": "b.pdf", "total_pages": 30, "pages": list(range(1, 13)),
                           "path": "/derived/b.pdf.pages/p0001.0123456789abcdef.d400.sheet-ab12.v1.png"},
    }
    monkeypatch.setattr(M.tool_dispatch, "run_tool", lambda name, *a, **kw: (results[name], set(), [], []))
    _call("pdf_bookmarks", {"doc_id": "a.pdf"})
    _call("pdf_thumbnails", {"doc_id": "b.pdf", "pages": "1-12"})
    rows = [json.loads(line) for path in sorted(log_dir.glob("calls-*.jsonl"))
            for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [(row["tool"], row["args"]["doc"], row["args"]["range"], row.get("facts")) for row in rows] == [
        ("pdf_bookmarks", "a.pdf", "しおり", {"listed": ["a.pdf"]}),
        ("pdf_thumbnails", "b.pdf", "ページ 1-12 の縮小一覧", {"listed": ["b.pdf"]})]
    st = SimpleNamespace(_call_log_dir=log_dir, turn_uid="t1", codex_home=tmp_path, _shape_attempts=set(), _mcp_error_codes=[],
                         _mcp_read_docs=[], _mcp_listed_docs=[], codex_question=None, _ledger_review_reverted=False,
                         _personal=SimpleNamespace(files=[], read_rels=[]), _mcp_tool_result_clipped=0,
                         _mcp_search_truncated=0, _mcp_coverage_write_failed=0, _wall_clock_state={"hit": False})
    turn_candidates._absorb_call_facts(st)
    assert st._mcp_read_docs == [] and st._mcp_listed_docs == ["a.pdf", "b.pdf"]
    assert tool_call_log.call_facts(log_dir, "t1").reads == []


def test_progress_labels_and_the_guide_lines():
    assert codex_attempt._TOOL_LABELS["pdf_bookmarks"] == "原本のしおりを確認（PDF）"
    assert codex_attempt._TOOL_LABELS["pdf_thumbnails"] == "原本のページの縮小一覧を確認（PDF）"
    assert "pdf_bookmarks（しおり）→ pdf_thumbnails（縮小一覧）" in A._IMAGE_CHECK_BULLET
    assert "section_reached" in A._IMAGE_CHECK_BULLET
    assert "pdf_bookmarks（しおり）を使う" in A._NO_IMAGE_CHECK_BULLET
    assert "pdf_thumbnails" not in A._NO_IMAGE_CHECK_BULLET and "pdf_bookmarks" not in A.AGENTS_MD_PLAIN
