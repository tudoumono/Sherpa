"""`pdf_page_ocr` を道具の一覧に出す形と、台帳・呼び出しの記録・読んだ資料の事実への載り方。"""
from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")

from sherpa import mcp_server as M  # noqa: E402


@pytest.fixture(autouse=True)
def _world(monkeypatch):
    monkeypatch.setenv("SHERPA_MCP_WORLD", "v1")
    for name in ("SHERPA_MCP_SCOPE", "SHERPA_MCP_LAYER", "SHERPA_MCP_TOOLSET", "SHERPA_MCP_IMAGE_INPUT"):
        monkeypatch.delenv(name, raising=False)


def _names() -> set[str]:
    return {t["name"] for t in M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]}


def _call(monkeypatch, result, args):
    monkeypatch.setattr(M.tool_dispatch, "run_tool", lambda *a, **kw: (result, set(), [], []))
    return M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "pdf_page_ocr", "arguments": args}})


@pytest.mark.parametrize("env, shown", [
    ({}, True), ({"SHERPA_MCP_IMAGE_INPUT": "0"}, True), ({"SHERPA_OCR_ENABLED": "0"}, True),
    ({"SHERPA_MCP_LAYER": "code"}, False), ({"SHERPA_MCP_TOOLSET": "plain"}, False),
    ({"SHERPA_MCP_TOOLSET": "personal"}, False), ({"SHERPA_MCP_TOOLSET": "plan"}, True),
])
def test_tool_is_listed_with_the_pdf_readers(monkeypatch, env, shown, all_reader_kinds):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    names = _names()
    assert ("pdf_page_ocr" in names) is shown
    if env == {"SHERPA_MCP_IMAGE_INPUT": "0"}:
        assert "pdf_page_image" not in names


def test_call_log_counts_lines_and_the_read_fact_names_the_document(tmp_path, monkeypatch):
    log_dir = tmp_path / "toolcalls"
    monkeypatch.setenv("SHERPA_MCP_CALL_LOG_DIR", str(log_dir))
    monkeypatch.setenv("SHERPA_MCP_TURN_ID", "t1")
    done = {"doc_id": "a.pdf", "page": 2, "text": "一\n二", "line_count": 2, "low_confidence_lines": 0,
            "inputs": {"total": 1, "done": 1}, "observation_kind": "AI画像観測（原本確定値ではない）"}
    _call(monkeypatch, done, {"doc_id": "a.pdf", "page": 2})
    _call(monkeypatch, {"error": "x", "error_code": "ocr_no_target"}, {"doc_id": "a.pdf", "page": 3})
    rows = [json.loads(line) for path in sorted(log_dir.glob("calls-*.jsonl"))
            for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [(row["tool"], row.get("count"), row["args"]["doc"], row["args"]["range"]) for row in rows] == [
        ("pdf_page_ocr", 2, "a.pdf", "ページ 2 の OCR"), ("pdf_page_ocr", None, "a.pdf", "ページ 3 の OCR")]
    assert rows[0]["facts"] == {"read": ["a.pdf"], "got": [{"doc": "a.pdf", "loc": "p.2"}]} and "facts" not in rows[1]
