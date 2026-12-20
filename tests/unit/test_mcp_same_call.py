"""同じ呼び出しへの短い返し（`mcp_same_call`）の単体試験。v1 フィクスチャを MCP の入口（`mcp_server.handle`）から呼ぶ。"""
from __future__ import annotations

import json
import os

import pytest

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


_READ = ("read_doc", {"doc_id": "sample.md"})
_AROUND = ("read_around", {"doc_id": "sample.md", "line": 6, "window": 6})


@pytest.fixture
def sample(tmp_path, monkeypatch):
    monkeypatch.setenv("SHERPA_MCP_WORLD_ROOT", str(tmp_path))
    monkeypatch.setenv("SHERPA_MCP_TURN_ID", "turn-a")
    file = tmp_path / "sample.md"
    file.write_text(("CHECK " + "架空の手順。" * 10 + "\n") * 12, encoding="utf-8")
    return file


@pytest.mark.parametrize("first,second", [(_READ, _AROUND), (_AROUND, _READ)])
def test_equal_numbered_text_across_readers_keeps_location_log_and_refetch(sample, first, second, monkeypatch):
    directory = sample.parent / "calls"
    monkeypatch.setenv("SHERPA_MCP_CALL_LOG_DIR", str(directory))
    monkeypatch.setattr(mcp_context.DEFAULT, "call_log_writer", None)
    full, _ = _call(*first)
    short, error = _call(*second)
    assert not error and short["same_as_call"] == 1 and "text" not in short["summary"]
    assert short["summary"]["doc_id"] == sample.name
    assert (short["summary"]["start_line"], short["summary"]["end_line"]) == (1, 12)
    assert short["refetch"] == {"tool": second[0], "arguments": second[1]}
    _, row = _rows(directory)
    assert row["same_as_call"] == 1 and row["facts"]["read"] == [sample.name]
    assert row["facts"]["got"][0]["doc"] == sample.name
    assert "架空" not in json.dumps(row, ensure_ascii=False)
    _call(*first)
    again, _ = _call(short["refetch"]["tool"], short["refetch"]["arguments"])
    assert again["text"] == full["text"]
    assert all(short["summary"][k] == v for k, v in again.items() if k != "text")
    assert len(json.dumps(short, ensure_ascii=False).encode()) < len(json.dumps(again, ensure_ascii=False).encode())


def test_same_words_on_other_lines_and_changed_version_stay_whole(sample):
    front, _ = _call("read_around", {"doc_id": sample.name, "line": 3, "window": 3})
    back, _ = _call("read_doc", {"doc_id": sample.name, "start_line": 7})
    assert front["text"].startswith("1: CHECK") and back["text"].startswith("7: CHECK")
    original, _ = _call(*_READ)
    replacement = sample.with_suffix(".new")
    replacement.write_bytes(sample.read_bytes())
    replacement.replace(sample)
    assert _call(*_AROUND)[0]["text"] == original["text"]


def test_cross_reader_does_not_cross_users_turns_or_scope(sample, monkeypatch):
    original, _ = _call(*_READ)
    other = mcp_context.McpContext(dict(os.environ))
    assert _call(*_AROUND, other)[0]["text"] == original["text"]
    monkeypatch.setenv("SHERPA_MCP_TURN_ID", "turn-b")
    assert _call(*_AROUND)[0]["text"] == original["text"]
    monkeypatch.delenv("SHERPA_MCP_SCOPE_ALL")
    assert _call(*_READ)[1]


def test_cross_reader_rechecks_exclusions(sample, monkeypatch):
    from sherpa import path_rules
    _call(*_READ)
    monkeypatch.setenv(path_rules.ENV_KEY, json.dumps({"v1": [{"path": sample.name, "kind": "exclude"}]}))
    body, error = _call(*_AROUND)
    assert error and "error" in body and "same_as_call" not in body


def test_cross_reader_refetch_returns_full_text_after_temporary_exclusion(sample, monkeypatch):
    from sherpa import path_rules
    original, _ = _call(*_READ)
    assert _call(*_AROUND)[0]["same_as_call"] == 1
    with monkeypatch.context() as excluded:
        excluded.setenv(path_rules.ENV_KEY, json.dumps({"v1": [{"path": sample.name, "kind": "exclude"}]}))
        assert _call(*_AROUND)[1]
    again, error = _call(*_AROUND)
    assert not error and again["text"] == original["text"]


@pytest.mark.parametrize("case", ["missing_turn", "scope", "small"])
def test_cross_reader_needs_a_turn_same_scope_and_size_saving(sample, monkeypatch, case):
    if case == "missing_turn":
        monkeypatch.delenv("SHERPA_MCP_TURN_ID")
    if case == "small":
        sample.write_text("見出し\n本文", encoding="utf-8")
    original, _ = _call(*_READ)
    if case == "scope":
        monkeypatch.delenv("SHERPA_MCP_SCOPE_ALL")
        monkeypatch.setenv("SHERPA_MCP_SCOPE", sample.name)
    assert _call("read_around", {"doc_id": sample.name, "line": 1, "window": 12})[0]["text"] == original["text"]


def test_search_hit_and_partial_read_leave_full_read_available(sample, monkeypatch):
    assert _call("ripgrep_search", {"query": "CHECK"})[0]["hits"]
    monkeypatch.setenv("SHERPA_MCP_READER_BUDGET_BYTES", "1200")
    partial, _ = _call(*_AROUND)
    assert partial["text_truncated"] and partial["continue_with"]["tool"] == "read_doc"
    monkeypatch.delenv("SHERPA_MCP_READER_BUDGET_BYTES")
    full, _ = _call(*_READ)
    assert full["text"].startswith(partial["text"]) and full["total_lines"] == 12
    continuation = partial["continue_with"]
    assert _call(continuation["tool"], continuation["arguments"])[0]["text"]


@pytest.fixture
def numbered(sample):
    sample.write_text("".join(f"手順 {i} の確認項目と照合内容\n" for i in range(1, 301)), encoding="utf-8")
    return sample


def _window(line, window):
    return "read_around", {"doc_id": "sample.md", "line": line, "window": window}


@pytest.mark.parametrize("first,second,omitted", [
    (_window(50, 50), _window(115, 35), (82, 98)),
    (_window(115, 35), _window(50, 50), (82, 98)),
    (_READ, _window(115, 35), (82, 148)),
    (_window(115, 35), _READ, (82, 148)),
])
def test_overlap_keeps_new_lines_both_edges_and_refetch(numbered, first, second, omitted, monkeypatch):
    directory = numbered.parent / "calls"
    monkeypatch.setenv("SHERPA_MCP_CALL_LOG_DIR", str(directory))
    monkeypatch.setattr(mcp_context.DEFAULT, "call_log_writer", None)
    previous, _ = _call(*first)
    short, _ = _call(*second)
    start, end = omitted
    assert short["reused_lines"] == {"call": 1, "start_line": start, "end_line": end}
    assert "same_as_call" not in short and "same_as_call" not in _rows(directory)[1]
    assert short["refetch"] == {"tool": second[0], "arguments": second[1]}
    again, _ = _call(short["refetch"]["tool"], short["refetch"]["arguments"])
    assert "reused_lines" not in again and "same_as_call" not in again
    lines = short["text"].split("\n")
    marker = next(i for i, line in enumerate(lines) if "省略" in line)
    assert str(start) in lines[marker] and str(end) in lines[marker]
    original = [line for line in previous["text"].split("\n") if start <= int(line.partition(":")[0]) <= end]
    lines[marker:marker + 1] = original
    assert "\n".join(lines) == again["text"]
    assert all(short[k] == v for k, v in again.items() if k != "text")
    assert len(json.dumps(short, ensure_ascii=False).encode()) < len(json.dumps(again, ensure_ascii=False).encode())
    if second == _READ:
        continuation = short["continue_with"]
        assert _call(continuation["tool"], continuation["arguments"])[0]["start_line"] == 201


@pytest.mark.parametrize("change", ["version", "scope", "turn"])
def test_overlap_and_identical_arguments_need_unchanged_source(numbered, monkeypatch, change):
    previous, _ = _call(*_window(50, 50))
    if change == "version":
        replacement = numbered.with_suffix(".new")
        replacement.write_bytes(numbered.read_bytes())
        replacement.replace(numbered)
    elif change == "scope":
        monkeypatch.delenv("SHERPA_MCP_SCOPE_ALL")
        monkeypatch.setenv("SHERPA_MCP_SCOPE", numbered.name)
    else:
        monkeypatch.setenv("SHERPA_MCP_TURN_ID", "turn-b")
    assert "reused_lines" not in _call(*_window(115, 35))[0]
    assert _call(*_window(50, 50))[0] == previous


def test_partial_overlap_does_not_make_new_lines_a_reference(numbered):
    _call(*_window(50, 50))
    assert "reused_lines" in _call(*_window(115, 35))[0]
    following, _ = _call(*_window(150, 30))
    assert "reused_lines" not in following and following["text"].startswith("120: ")


def test_refetch_after_short_reply_eviction_returns_the_entire_window(numbered, monkeypatch):
    from sherpa import mcp_same_call
    monkeypatch.setattr(mcp_same_call, "RECORD_MAX", 2)
    _call(*_window(50, 50))
    short, _ = _call(*_window(115, 35))
    assert "reused_lines" in short
    _call(*_window(200, 5))
    _call(*_window(250, 5))
    again, _ = _call(short["refetch"]["tool"], short["refetch"]["arguments"])
    assert "reused_lines" not in again and len(again["text"].split("\n")) == 71
    assert _call(*_window(115, 35))[0]["same_as_call"] == 5


def test_clipped_window_keeps_continuation_and_text(numbered, monkeypatch):
    _call(*_READ)
    monkeypatch.setenv("SHERPA_MCP_READER_BUDGET_BYTES", "1800")
    clipped, _ = _call(*_window(115, 35))
    assert clipped["text_truncated"] and clipped["continue_with"]["tool"] == "read_doc"
    assert "reused_lines" not in clipped and "省略" not in clipped["text"]


def test_same_page_keeps_continuation_and_small_read_is_not_expanded(numbered):
    first, _ = _call(*_READ)
    again, _ = _call(*_READ)
    assert again["same_as_call"] == 1 and again["continue_with"] == first["continue_with"]
    small, _ = _call(*_window(250, 1))
    assert _call(*_window(250, 1))[0] == small


def test_first_complete_read_doc_after_a_window_is_whole_and_the_next_one_short(sample):
    _call(*_window(4, 4))
    whole, _ = _call(*_READ)
    assert "reused_lines" not in whole and len(whole["text"].split("\n")) == 12
    assert _call(*_READ)[0]["same_as_call"] == 2


def test_partial_line_and_start_char_are_returned_whole_even_on_repeat(sample, monkeypatch):
    sample.write_text("長い行の途中です。" * 500, encoding="utf-8")
    monkeypatch.setenv("SHERPA_MCP_READER_BUDGET_BYTES", "2000")
    first, _ = _call(*_READ)
    assert first["partial_line"] and first["next_char"] > 0
    assert _call(*_READ)[0] == first
    next_call = first["continue_with"]
    args = next_call["arguments"]
    assert args["start_char"] == first["next_char"]
    page, _ = _call(next_call["tool"], args)
    assert page["start_char"] == first["next_char"] and page["next_char"] > page["start_char"]
    assert _call(next_call["tool"], args)[0] == page


@pytest.mark.parametrize("name,args,body", [
    ("es_search", {"query": "手順"}, {"hits": [
        {"doc_id": "sample.md", "line": 2, "text": "手順  A, B: C", "highlight_fragment": True},
        {"doc_id": "sample.md", "line": 2, "text": "手順  A, B: C", "locator": "表1"}]}),
    ("graph_impact", {"canonical_id": "m1"}, {"impact": [{"canonical_id": "m2", "route": [0]}],
                                             "edges": [{"from": "m2", "to": "m1", "rule": "X: Y, Z"}]}),
])
def test_compact_json_preserves_all_fields_and_small_repeats(sample, name, args, body):
    ctx = mcp_context.McpContext(dict(os.environ))
    ctx.run_tool_hook = lambda *a, **kw: (body, set(), [], [])
    for _ in range(2):
        resp = M.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                         "params": {"name": name, "arguments": args}}, ctx)
        text = resp["result"]["content"][0]["text"]
        assert json.loads(text) == body
        assert len(text.encode()) < len(json.dumps(body, ensure_ascii=False).encode())


def test_long_page_only_shortens_an_identical_call_on_the_same_version(sample, monkeypatch):
    monkeypatch.setenv("SHERPA_MCP_TOOL_WINDOW_CAP", "513")
    sample.write_text("確認\n" * 514, encoding="utf-8")
    first, error = _call(*_READ)
    assert not error and first["end_line"] == 513
    short, _ = _call(*_READ)
    assert short["same_as_call"] == 1 and short["continue_with"] == first["continue_with"]
    assert _call(short["refetch"]["tool"], short["refetch"]["arguments"])[0] == first
    assert "reused_lines" not in _call(*_window(100, 90))[0]
    replacement = sample.with_suffix(".new")
    replacement.write_bytes(sample.read_bytes())
    replacement.replace(sample)
    assert _call(*_READ)[0] == first
