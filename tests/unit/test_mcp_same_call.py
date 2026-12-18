"""同じ呼び出しへの短い返し（`mcp_same_call`）の単体試験。v1 フィクスチャを MCP の入口（`mcp_server.handle`）から呼ぶ。"""
from __future__ import annotations

import json
import os

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")
os.environ["SHERPA_MCP_WORLD"] = "v1"
os.environ.pop("SHERPA_MCP_SCOPE", None)
from sherpa import mcp_context
from sherpa import mcp_server as M

_DOC = "4期/02_保守/03_運用手順/締めバッチ運用手順.md"


def _call(name, arguments, ctx=None):
    resp = M.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
                    ctx)
    return json.loads(resp["result"]["content"][0]["text"]), resp["result"]["isError"]


def _rows(directory):
    return [json.loads(line) for p in sorted(directory.glob("calls-*.jsonl"))
            for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_the_same_call_gets_the_gist_and_the_refetch_gives_the_whole_result_again():
    first, _ = _call("read_doc", {"doc_id": _DOC})
    short, is_error = _call("read_doc", {"doc_id": _DOC})
    assert not is_error and short["same_as_call"] == 1 and short["tool"] == "read_doc" and short["notice"]
    # 前の結果を文脈から失っていても、要点だけで資料と範囲が分かり、取り直しの呼び出しがそのまま使える
    assert {k: short["summary"][k] for k in ("doc_id", "start_line", "end_line", "total_lines")} == {
        k: first[k] for k in ("doc_id", "start_line", "end_line", "total_lines")}
    assert "text" not in short["summary"] and short["summary"]["omitted_bytes"]["text"] > 0
    assert short["refetch"] == {"tool": "read_doc", "arguments": {"doc_id": _DOC}}
    again, _ = _call(short["refetch"]["tool"], short["refetch"]["arguments"])
    assert again == first
    assert "same_as_call" in _call("read_doc", {"doc_id": _DOC})[0]  # 全文を返した後は、また短く返す


def test_the_refetch_gives_the_whole_result_even_after_other_calls():
    first, _ = _call("ripgrep_search", {"query": "TAX"})
    short, _ = _call("ripgrep_search", {"query": "TAX"})
    assert short["summary"]["list_counts"]["hits"] == len(first["hits"])
    _call("read_doc", {"doc_id": _DOC})
    _call("list_docs", {})
    assert _call("ripgrep_search", {"query": "TAX"})[0] == first


def test_other_arguments_and_other_contexts_get_the_whole_result():
    first, _ = _call("read_doc", {"doc_id": _DOC})
    assert _call("read_doc", {"doc_id": _DOC, "start_line": 2})[0]["start_line"] == 2
    other = mcp_context.McpContext(dict(os.environ))
    assert _call("read_doc", {"doc_id": _DOC}, other)[0] == first
    assert "same_as_call" in _call("read_doc", {"doc_id": _DOC}, other)[0]


def test_a_changed_result_is_returned_whole(monkeypatch):
    results = iter([{"hits": ["a"]}, {"hits": ["b"]}, {"hits": ["b"]}])
    monkeypatch.setattr(M.tool_dispatch, "run_tool", lambda *a, **kw: (next(results), set(), [], []))
    assert _call("ripgrep_search", {"query": "x"})[0]["hits"] == ["a"]
    assert _call("ripgrep_search", {"query": "x"})[0]["hits"] == ["b"]
    assert _call("ripgrep_search", {"query": "x"})[0]["same_as_call"] == 2


def test_errors_and_partial_results_are_never_shortened(monkeypatch):
    for _ in range(3):
        body, is_error = _call("read_doc", {"doc_id": "../outside.md"})
        assert is_error and body == {"error": "doc_id が無効、または読み取り対象外です"}
    monkeypatch.setattr(M.tool_dispatch, "run_tool",
                        lambda *a, **kw: ({"hits": [], "deadline_exceeded": True, "truncated": True}, set(), [], []))
    for _ in range(3):
        assert _call("ripgrep_search", {"query": "x"})[0]["deadline_exceeded"] is True


def test_excluded_docs_stay_refused_on_the_second_call(monkeypatch):
    from sherpa import path_rules
    monkeypatch.setenv(path_rules.ENV_KEY, json.dumps({"v1": [{"path": _DOC, "kind": "exclude"}]}))
    first = _call("read_doc", {"doc_id": _DOC})
    assert first == _call("read_doc", {"doc_id": _DOC}) and first[1] is True


def test_the_call_log_keeps_the_whole_summary_and_the_facts_and_marks_the_short_reply(tmp_path, monkeypatch):
    monkeypatch.setenv("SHERPA_MCP_CALL_LOG_DIR", str(tmp_path / "calls"))
    monkeypatch.setenv("SHERPA_MCP_TURN_ID", "t1")
    monkeypatch.setattr(mcp_context.DEFAULT, "call_log_writer", None)
    _call("read_doc", {"doc_id": _DOC})
    _call("read_doc", {"doc_id": _DOC})
    one, two = _rows(tmp_path / "calls")
    assert "same_as_call" not in one and two["same_as_call"] == 1
    assert two["facts"] == one["facts"] and one["facts"]["read"] == [_DOC] and [g["doc"] for g in one["facts"]["got"]] == [_DOC]
    assert {k: v for k, v in two.items() if k not in ("seq", "call_id", "ts", "ms", "same_as_call")} == {
        k: v for k, v in one.items() if k not in ("seq", "call_id", "ts", "ms")}


def test_the_tool_name_is_prefixed_for_ollama(monkeypatch):
    monkeypatch.setenv("SHERPA_MCP_TOOL_PREFIXED", "1")
    _call("read_doc", {"doc_id": _DOC})
    short, _ = _call("read_doc", {"doc_id": _DOC})
    assert short["tool"] == short["refetch"]["tool"] == "mcp__sherpa.read_doc"
