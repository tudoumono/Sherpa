"""`sherpa/providers/codex/activity.py::_summarize_session_file` の出力の固定のケース（境界はセッション記録の JSONL だけ）。

`_summarize_session_file` の戻り値の全体と、それを使う `summarize_turn` の戻り値の全体、`sherpa` ロガーの記録を持つ。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import _function_golden as fg

BASE = 2_000_000_000.0


def _activity():
    from sherpa.providers.codex import activity
    return activity


def targets():
    return [_activity()]


def _iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _meta(tid, **extra):
    return {"type": "session_meta", "payload": {"id": tid, **extra}}


def _ev(t, payload):
    return {"type": "event_msg", "timestamp": _iso(BASE + t), "payload": payload}


def _item(t, payload):
    return {"type": "response_item", "timestamp": _iso(BASE + t), "payload": payload}


def _tokens(t, inp, cached, out, reasoning, *, cache_write=None, where="details"):
    last = {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out,
            "reasoning_output_tokens": reasoning}
    if cache_write is not None and where == "details":
        last["input_tokens_details"] = {"cache_write_tokens": cache_write}
    elif cache_write is not None:
        last["cache_write_tokens"] = cache_write
    return _ev(t, {"type": "token_count", "info": {"last_token_usage": last}})


def _mcp(t, tool, text, *, call_id=None, is_error=False, secs=0, nanos=0):
    payload = {"type": "mcp_tool_call_end", "invocation": {"server": "s", "tool": tool},
               "duration": {"secs": secs, "nanos": nanos},
               "result": {"Ok": {"content": [{"type": "text", "text": text}], "isError": is_error}}}
    if call_id is not None:
        payload["call_id"] = call_id
    return _ev(t, payload)


def _line(rec):
    return rec if isinstance(rec, (bytes, str)) else json.dumps(rec, ensure_ascii=False)


def _write(path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        for item in lines:
            text = _line(item)
            f.write((text if isinstance(text, bytes) else text.encode("utf-8")) + b"\n")


def _file(lines, *, min_epoch=BASE):
    def case(tmp):
        path = tmp / "session.jsonl"
        _write(path, lines() if callable(lines) else lines)
        with fg.LogCapture() as logs:
            summary = _activity()._summarize_session_file(path, min_epoch=min_epoch)
        return {"summary": summary, "logs": logs}
    return case


def _mixed():
    return [
        _meta("parent-1"),
        "",
        {"type": "turn_context", "timestamp": _iso(BASE - 10), "payload": {"model": "old-model"}},
        _tokens(-10, 999, 999, 999, 999, cache_write=999),
        {"type": "turn_context", "timestamp": _iso(BASE + 1), "payload": {"model": 7}},
        {"type": "turn_context", "timestamp": _iso(BASE + 1), "payload": {"model": "model-a"}},
        {"type": "turn_context", "timestamp": _iso(BASE + 1), "payload": {"model": "model-b"}},
        _tokens(2, 100, 20, 30, 5, cache_write=4),
        _mcp(3, "search_docs", json.dumps({"hits": [1], "text_truncated": True, "truncated": True}),
             call_id="mcp-1", secs=1, nanos=250_000_000),
        _item(3.1, {"type": "function_call", "name": "search_docs", "call_id": "mcp-1"}),
        _mcp(4, "read_doc", json.dumps({"error": "x"}), is_error=True, secs="bad"),
        _ev(4.5, {"type": "mcp_tool_call_end", "invocation": {"tool": "list_dirs"}, "result": {"Err": "down"}}),
        _ev(4.6, {"type": "mcp_tool_call_end", "invocation": {"tool": "list_dirs"},
                  "result": {"Ok": {"content": [{"type": "text", "text": "plain"}]}}}),
        _ev(4.7, {"type": "mcp_tool_call_end", "invocation": {"tool": "list_dirs"},
                  "result": {"Ok": {"content": "not-a-list", "isError": False}}}),
        _ev(4.8, {"type": "mcp_tool_call_end", "invocation": "broken", "call_id": "mcp-2"}),
        _item(4.9, {"type": "function_call", "name": "mcp_probe", "call_id": "mcp-2"}),
        {"type": "compacted", "timestamp": _iso(BASE + 5), "payload": {}},
        _tokens(6, 40, 5, 10, 1, cache_write=6, where="top"),
        _item(7, {"type": "function_call", "name": "exec_command", "call_id": "x-1"}),
        _item(7.1, {"type": "function_call_output", "call_id": "x-1", "output": "out\nExit code: 2\n"}),
        _item(7.2, {"type": "function_call", "name": "shell", "call_id": "x-2"}),
        _item(7.3, {"type": "function_call_output", "call_id": "x-2",
                    "output": json.dumps({"output": "bwrap: denied", "metadata": {"exit_code": 1}})}),
        _item(7.4, {"type": "custom_tool_call", "name": "exec", "call_id": "x-3"}),
        _item(7.5, {"type": "custom_tool_call_output", "call_id": "x-3",
                    "output": [{"type": "input_text", "text": json.dumps({"exit_code": 0})}, {"text": "日本語"}]}),
        _item(7.6, {"type": "function_call", "name": "exec_command"}),
        _item(7.7, {"type": "function_call", "name": "", "call_id": "x-4"}),
        _item(7.8, {"type": "function_call_output", "call_id": "unknown-id", "output": "orphan"}),
        _item(7.9, {"type": "custom_tool_call", "name": "apply_patch", "call_id": "x-5"}),
        _item(8, {"type": "tool_search_call", "call_id": "ts-1"}),
        _item(8.1, {"type": "tool_search_output", "call_id": "ts-1", "tools": [{"name": "検索"}, {"name": "b"}]}),
        _item(8.2, {"type": "tool_search_call"}),
        _item(8.3, {"type": "web_search_call"}),
        _item(8.4, {"type": "web_search_call"}),
        _ev(9, {"type": "task_started"}),
        _ev(9.1, {"type": "future_kind"}),
        _ev(9.2, {"type": ["list"]}),
        _ev(9.3, None),
        _item(9.4, {"type": {"bad": 1}}),
        _item(9.5, {"type": "reasoning"}),
        _item(9.6, {"type": "unknown_item"}),
        _item(9.7, "not-a-dict"),
        {"type": "world_state", "timestamp": _iso(BASE + 9.8)},
        {"type": "new_top_kind", "timestamp": _iso(BASE + 9.9)},
        {"type": ["bad"], "timestamp": _iso(BASE + 9.95)},
        "{not json",
        "[1, 2]",
        b"\xff\xfe broken utf-8",
        _ev(10, {"type": "token_count", "info": {"last_token_usage": "not-a-dict"}}),
        _ev(10.1, {"type": "token_count", "info": None}),
        _ev(10.2, {"type": "token_count", "info": {"last_token_usage": {
            "input_tokens": True, "cached_input_tokens": 1, "output_tokens": 1, "reasoning_output_tokens": 1}}}),
        _ev(10.3, {"type": "token_count", "info": {"last_token_usage": {
            "input_tokens": 1, "cached_input_tokens": 1, "output_tokens": "2", "reasoning_output_tokens": 1}}}),
        {"type": "event_msg", "timestamp": "not-a-time", "payload": {"type": "task_started"}},
        {"type": "event_msg", "payload": {"type": "task_started"}},
        _tokens(11, 7, 0, 0, 0, cache_write=1),
        {"type": "compacted", "timestamp": _iso(BASE + 12)},
    ]


def _mixed_unknown_cache():
    lines = _mixed()
    lines.insert(-1, _tokens(11.5, 1, 1, 1, 1))
    return lines


def _cap():
    return [_meta("cap")] + [_tokens(1 + i * 0.001, 1, 0, 1, 0) for i in range(1002)] + [
        {"type": "compacted", "timestamp": _iso(BASE + 5)}, _tokens(6, 2, 2, 2, 2)]


def _cap_edge():
    return [_meta("edge")] + [_tokens(1 + i * 0.001, i, 0, 0, 0) for i in range(1000)] + [
        {"type": "compacted", "timestamp": _iso(BASE + 5)}]


def _no_rounds():
    return [_meta("idle"), {"type": "compacted", "timestamp": _iso(BASE + 1)},
            _item(2, {"type": "function_call", "name": "exec_command", "call_id": "c"}),
            _item(3, {"type": "function_call_output", "call_id": "c", "output": "no code here"})]


def _boundary_epoch():
    return [_meta("edge"), _tokens(0, 1, 1, 1, 1), _tokens(-0.001, 50, 50, 50, 50), _tokens(0.001, 2, 2, 2, 2)]


def _unopenable_dir(tmp):
    (tmp / "dir.jsonl").mkdir()
    with fg.LogCapture() as logs:
        return {"summary": _activity()._summarize_session_file(tmp / "dir.jsonl", min_epoch=None), "logs": logs}


def _missing_file(tmp):
    return _activity()._summarize_session_file(tmp / "absent.jsonl", min_epoch=None)


def _turn(tmp):
    home = tmp / "home"
    sessions = home / "sessions" / "2099" / "01"
    parent_1 = [_meta("p1"), {"type": "turn_context", "timestamp": _iso(BASE + 1), "payload": {"model": "m1"}},
                _tokens(2, 10, 1, 2, 0, cache_write=3), {"type": "compacted", "timestamp": _iso(BASE + 3)},
                _tokens(4, 5, 0, 1, 0, cache_write=1), _mcp(5, "search_docs", "{}", call_id="c1"),
                _item(6, {"type": "function_call", "name": "exec_command", "call_id": "e1"}),
                _item(7, {"type": "function_call_output", "call_id": "e1", "output": "Exit code: 3"})]
    parent_2 = [_meta("p2"), {"type": "turn_context", "timestamp": _iso(BASE + 8), "payload": {"model": "m2"}},
                _tokens(9, 1, 1, 1, 1), {"type": "compacted", "timestamp": _iso(BASE + 10)},
                _mcp(11, "search_docs", json.dumps({"truncated": True}))]
    child = [_meta("c1", parent_thread_id="p1", thread_source="subagent"),
             _tokens(-5, 900, 900, 900, 900), _tokens(3, 4, 0, 1, 0, cache_write=2),
             _ev(4, {"type": "odd_event"})]
    old_child = [_meta("c-old"), _tokens(3, 8, 0, 0, 0)]
    stale_child = [_meta("c-stale", parent_thread_id="p1", thread_source="subagent"), _tokens(3, 6, 0, 0, 0)]
    files = [("a-p1.jsonl", parent_1, 30), ("b-p2.jsonl", parent_2, 40), ("c-child.jsonl", child, 20),
             ("d-old.jsonl", old_child, 10), ("e-stale.jsonl", stale_child, -100),
             ("f-dup.jsonl", [_meta("p1"), _tokens(2, 77, 0, 0, 0)], 5),
             ("g-noid.jsonl", [_meta(None)], 4), ("h-list.jsonl", [_meta(["x"])], 3),
             ("i-badhead.jsonl", ["not json at all"], 2), ("j-empty.jsonl", [], 1)]
    for name, lines, dt in files:
        path = sessions / name
        _write(path, lines)
        os.utime(path, (BASE + dt, BASE + dt))
    (sessions / "k-dir.jsonl").mkdir()
    os.utime(sessions / "k-dir.jsonl", (BASE + 0.5, BASE + 0.5))
    with fg.LogCapture() as logs:
        turn = _activity().summarize_turn(
            home, parent_thread_ids=["p1", "", "p1", "p2", "p-absent", 5],
            turn_started_wall=BASE, settings={"depth": "normal"}, phases_ms={"prepare": 1})
    return {"turn": turn, "logs": logs}


def _turn_single_parent(tmp):
    home = tmp / "home"
    path = home / "sessions" / "x" / "p.jsonl"
    _write(path, [_meta("solo"), _tokens(1, 3, 0, 0, 0), {"type": "compacted", "timestamp": _iso(BASE + 2)}])
    os.utime(path, (BASE + 1, BASE + 1))
    with fg.LogCapture() as logs:
        turn = _activity().summarize_turn(home, parent_thread_ids=["solo"],
                                          turn_started_wall=BASE, settings={}, phases_ms={})
    return {"turn": turn, "logs": logs}


def _turn_no_parent(tmp):
    home = tmp / "home"
    path = home / "sessions" / "c.jsonl"
    _write(path, [_meta("legacy-child"), _tokens(1, 2, 0, 0, 0)])
    os.utime(path, (BASE + 1, BASE + 1))
    with fg.LogCapture() as logs:
        turn = _activity().summarize_turn(home, parent_thread_ids=None,
                                          turn_started_wall=BASE, settings={}, phases_ms={})
    return {"turn": turn, "logs": logs}


CASES = {
    "mixed_rows": _file(_mixed),
    "mixed_rows_unknown_cache_write": _file(_mixed_unknown_cache),
    "mixed_rows_no_min_epoch": _file(_mixed, min_epoch=None),
    "rounds_cap_1002": _file(_cap),
    "rounds_cap_exactly_1000": _file(_cap_edge),
    "no_rounds_no_cache_key": _file(_no_rounds),
    "min_epoch_boundary": _file(_boundary_epoch),
    "mcp_call_id_not_string": _file([_meta("ids"), _mcp(1, "search_docs", "{}", call_id=["x"]),
                                     _mcp(2, "search_docs", "{}", call_id=7),
                                     _item(3, {"type": "function_call", "name": "search_docs", "call_id": 7})]),
    "only_meta": _file([_meta("bare")]),
    "head_not_json": _file(["{broken"]),
    "head_not_session_meta": _file([{"type": "turn_context", "payload": {}}]),
    "head_list": _file(["[1]"]),
    "empty_file": _file([]),
    "unopenable_directory": _unopenable_dir,
    "missing_file": _missing_file,
    "turn_two_parents_and_children": _turn,
    "turn_single_parent": _turn_single_parent,
    "turn_no_parent_legacy_child": _turn_no_parent,
}
