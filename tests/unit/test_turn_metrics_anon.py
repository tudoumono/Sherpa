"""scripts/turn_metrics_anon.py の単体テスト（架空の rollout を作って読むだけ）。"""
import hashlib
import importlib.util
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "turn_metrics_anon.py"
_SPEC = importlib.util.spec_from_file_location("turn_metrics_anon", SCRIPT)
tm = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tm)
sys.path.insert(0, str(SCRIPT.parent))
import trace_public_names as tpn  # noqa: E402

T0 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc)
MARKS = ["MARK_QUESTION", "MARK_QUERY", "MARK_DOC", "MARK_ARG", "MARK_ANSWER", "MARK_ERR", "MARK_TOOL", "MARK_PATH"]


def _ts(sec: float) -> str:
    return (T0 + timedelta(seconds=sec)).isoformat().replace("+00:00", "Z")


def _rec(sec, typ, payload):
    return {"timestamp": _ts(sec), "type": typ, "payload": payload}


def _usage(inp, cached, out, reasoning):
    u = {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out, "reasoning_output_tokens": reasoning}
    return {"type": "token_count", "info": {"total_token_usage": {"input_tokens": inp * 7 + out, **u}, "last_token_usage": u}}


def _write(tmp_path: Path, recs: list, conv="12") -> Path:
    d = tmp_path / "users" / "u1" / "workspace" / ".codex-sessions" / conv
    f = d / "sessions" / "2026" / "12" / "15" / "rollout-x.jsonl"
    f.parent.mkdir(parents=True)
    meta = {"timestamp": _ts(0), "type": "session_meta",
            "payload": {"id": "t1", "cli_version": "0.162.1", "thread_source": "user", "cwd": "/MARK_PATH/x"}}
    f.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in [meta] + recs) + "\n", encoding="utf-8")
    return d


def _write_thread(d: Path, name: str, meta: dict, recs: list) -> None:
    f = d / "sessions" / "2026" / "12" / "15" / name
    f.parent.mkdir(parents=True, exist_ok=True)
    head = {"timestamp": _ts(0), "type": "session_meta", "payload": meta}
    f.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in [head] + recs) + "\n", encoding="utf-8")


def _call(sec, name, args, cid, ns=None):
    p = {"type": "function_call", "name": name, "arguments": json.dumps(args), "call_id": cid}
    if ns:
        p["namespace"] = ns
    return _rec(sec, "response_item", p)


def _out(sec, cid, text):
    return _rec(sec, "response_item", {"type": "function_call_output", "call_id": cid,
                                       "output": [{"type": "input_text", "text": text}]})


def _fixture(tmp_path: Path) -> Path:
    rg = {"query": "MARK_QUERY", "doc": "MARK_DOC"}
    recs = [
        _rec(0, "event_msg", {"type": "task_started"}),
        _rec(0.5, "turn_context", {"model": "gpt-oss:20b", "effort": "low"}),
        _rec(1, "response_item", {"type": "message", "role": "user",
                                  "content": [{"type": "input_text", "text": "MARK_QUESTION"}]}),
        _call(6, "ripgrep_search", rg, "c1", "mcp__sherpa"),
        _rec(6.1, "event_msg", _usage(1000, 0, 50, 10)),
        _out(8, "c1", "a" * 100 + "MARK_DOC"[:0]),
        _call(10, "exec_command", {"cmd": "rg MARK_ARG /MARK_PATH | head"}, "c2"),
        _rec(10.1, "event_msg", _usage(1500, 1200, 60, 0)),
        _out(11, "c2", "b" * 50),
        _call(12, "ripgrep_search", rg, "c3", "mcp__sherpa"),
        _rec(12.1, "event_msg", _usage(2000, 100, 70, 0)),
        _out(13, "c3", "c" * 20),
        _rec(13.0, "event_msg", {"type": "mcp_tool_call_end", "call_id": "c9",
                                 "invocation": {"server": "sherpa", "tool": "read_doc", "arguments": {"doc": "MARK_DOC"}},
                                 "duration": {"secs": 3, "nanos": 0},
                                 "result": {"Ok": {"content": [{"type": "text", "text": "d" * 10}]}}}),
        _rec(13.2, "event_msg", {"type": "error", "message": "MARK_ERR"}),
        _rec(13.5, "compacted", {"message": "MARK_ANSWER"}),
        _rec(45, "response_item", {"type": "message", "role": "assistant",
                                   "content": [{"type": "output_text", "text": "MARK_ANSWER"}]}),
        _rec(45.1, "event_msg", _usage(2500, 2400, 80, 5)),
        _rec(46, "event_msg", {"type": "task_complete", "last_agent_message": "MARK_ANSWER"}),
    ]
    return _write(tmp_path, recs)


def _run(args: list[str]) -> str:
    r = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, check=True)
    return r.stdout


def test_metrics_counted(tmp_path):
    res = tm.analyze_conversation(_fixture(tmp_path))
    a = res["attempts"][0]
    assert res["meta"] == {"cli_version": "0.162.1", "model": "gpt-oss:20b", "effort": "low"}
    assert a["wall_s"] == 46 and a["first_tool_s"] == 6 and a["first_text_s"] == 45 and a["final_s"] == 45
    assert a["model_wait_s"] == 41
    assert [r["wait_s"] for r in a["rounds"]] == [6, 2, 1, 32]
    assert [r["input_tokens"] for r in a["rounds"]] == [1000, 1500, 2000, 2500]
    assert [r["cached_input_tokens"] for r in a["rounds"]] == [0, 1200, 100, 2400]
    assert [r["output_tokens"] for r in a["rounds"]] == [50, 60, 70, 80]
    assert [r["reasoning_tokens"] for r in a["rounds"]] == [10, 0, 0, 5]
    assert a["round_count"] == 4
    assert a["tool_calls"] == {"ripgrep_search": 2, "exec_command": 1, "read_doc": 1}
    assert a["tool_call_total"] == 4 and a["repeat_calls"] == 1
    assert a["tool_ms_sum"] == 6000 and a["tool_ms_max"] == 3000
    assert a["tool_bytes_max"] == 100 and a["tool_bytes_sum"] >= 170
    assert a["shell"] == {"calls": 1, "ms": 1000, "programs": {"rg": 1, "head": 1}}
    assert a["compactions"] == [{"at_s": 13.5, "input_before": 2000, "input_after": 2500}]
    assert a["cache_invalidations"] == 1
    assert a["errors"] == {"error": 1}
    assert a["final_answer"] == {"present": True, "chars": 11}
    assert a["gaps"] == {"count": 1, "sum_s": 31.5}


def test_unknown_tool_name_is_other(tmp_path):
    recs = [_rec(0, "event_msg", {"type": "task_started"}),
            _call(1, "secret_MARK_TOOL", {"a": 1}, "c1"), _out(2, "c1", "x")]
    a = tm.analyze_conversation(_write(tmp_path, recs))["attempts"][0]
    assert a["tool_calls"] == {"other": 1}


def test_mcp_function_call_counted_as_tool(tmp_path):
    recs = [_rec(0, "event_msg", {"type": "task_started"}),
            _call(1, "read_doc", {"doc": "MARK_DOC"}, "c1", "mcp__sherpa"), _out(3, "c1", "x")]
    a = tm.analyze_conversation(_write(tmp_path, recs))["attempts"][0]
    assert a["tool_calls"] == {"read_doc": 1} and a["tool_ms_sum"] == 2000 and a["shell"]["calls"] == 0


def test_continuation_marked(tmp_path):
    recs = [_rec(0, "event_msg", {"type": "task_started"}), _rec(5, "event_msg", {"type": "task_complete"}),
            _rec(6, "event_msg", {"type": "task_started"}), _rec(9, "event_msg", {"type": "task_complete"})]
    res = tm.analyze_conversation(_write(tmp_path, recs))
    assert [a["continuation"] for a in res["attempts"]] == [False, True]


def test_no_text_leaks_json_and_table(tmp_path):
    d = _fixture(tmp_path)
    for out in (_run([str(d)]), _run([str(d), "--table"]), _run(["--all", str(tmp_path / "users"), "--since", "2026-01-01"]),
                _run(["--all", str(tmp_path / "users"), "--since", "2026-01-01", "--table"])):
        for m in MARKS + ["u1", "rollout", "/"]:
            assert m not in out, m
    assert json.loads(_run([str(d)]))["conversations"][0]["attempts"][0]["round_count"] == 4


def test_show_ids(tmp_path):
    d = _fixture(tmp_path)
    assert json.loads(_run([str(d), "--show-ids"]))["conversations"][0]["conversation_id"] == "12"
    assert "conversation_id" not in json.loads(_run([str(d)]))["conversations"][0]


def _first(tmp_path, recs, conv="12"):
    return tm.analyze_conversation(_write(tmp_path, recs, conv))["attempts"][0]


def test_output_tokens_must_be_numeric(tmp_path):
    bad = {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 9},
           "last_token_usage": {"input_tokens": 5, "cached_input_tokens": 1, "output_tokens": "MARK_ERR",
                                "reasoning_output_tokens": float("nan")}}}
    recs = [_rec(0, "event_msg", {"type": "task_started"}), _call(1, "read_doc", {}, "c1"), _rec(1.1, "event_msg", bad)]
    r = _first(tmp_path, recs)["rounds"][0]
    assert r["output_tokens"] is None and r["reasoning_tokens"] is None


def test_meta_values_are_allowlisted(tmp_path):
    for model, version, want in (("llama3:8b-q4_companysecret", "0.162.1+corp-host", "other"),
                                 ("gpt-5\n", "1secret", "other"), ("gpt-oss:20b", "0.162.1\n", "gpt-oss:20b")):
        d = _write(tmp_path, [_rec(0, "event_msg", {"type": "task_started"}),
                              _rec(0.1, "turn_context", {"model": model, "effort": "MARK_ERR"})], conv=model[:3] + version[:3])
        # session_meta の版を差し替える
        f = next(d.glob("sessions/**/*.jsonl"))
        lines = f.read_text(encoding="utf-8").splitlines()
        head = json.loads(lines[0])
        head["payload"]["cli_version"] = version
        f.write_text("\n".join([json.dumps(head)] + lines[1:]) + "\n", encoding="utf-8")
        meta = tm.analyze_conversation(d)["meta"]
        assert meta["model"] == want and meta["cli_version"] is None and meta["effort"] is None
    assert tm.OPENAI_PUBLIC_MODELS == tpn.OPENAI_PUBLIC_MODELS and tm.OLLAMA_PUBLIC == tpn.OLLAMA_PUBLIC \
        and tm.OLLAMA_TAGS == tpn.OLLAMA_TAGS
    assert tm._ID_RE.fullmatch("12\n") is None


def test_hash_is_salted_per_run(tmp_path):
    d = _fixture(tmp_path)
    h1 = json.loads(_run([str(d)]))["conversations"][0]["conversation_hash"]
    h2 = json.loads(_run([str(d)]))["conversations"][0]["conversation_hash"]
    assert h1 != h2 and h1 != hashlib.sha1(b"12").hexdigest()[:8]


def test_broken_records_do_not_raise(tmp_path):
    recs = [_rec(0, "event_msg", {"type": "task_started"}),
            _call(1, "read_doc", {"a": "\ud800"}, ["bad"]), _out(2, ["bad"], "x"),
            {"timestamp": "0001-01-01T00:00:00Z", "type": "event_msg", "payload": {"type": "error"}},
            {"timestamp": "9999-12-31T23:59:59Z", "type": "event_msg", "payload": {"type": "error"}},
            _rec(3, "event_msg", {"type": "mcp_tool_call_end", "call_id": {"x": 1}, "invocation": {"tool": "read_doc"}})]
    a = _first(tmp_path, recs)
    assert a["tool_calls"] == {"read_doc": 2}


def test_child_thread_forms_are_children(tmp_path):
    d = _write(tmp_path, [_rec(0, "event_msg", {"type": "task_started"})])
    started = [_rec(0, "event_msg", {"type": "task_started"})]
    _write_thread(d, "rollout-b.jsonl", {"id": "c1", "parent_thread_id": "t1"}, started)
    _write_thread(d, "rollout-c.jsonl", {"id": "c2", "source": {"subagent": {"thread_spawn": {"parent_thread_id": "t1"}}}}, started)
    res = tm.analyze_conversation(d)
    assert len(res["attempts"]) == 1 and res["children"]["threads"] == 2


def test_parallel_calls_and_unbound_tokens_keep_alignment(tmp_path):
    recs = [_rec(0, "event_msg", {"type": "task_started"}),
            _call(2, "read_doc", {"a": 1}, "c1", "mcp__sherpa"), _call(2.1, "read_doc", {"a": 2}, "c2", "mcp__sherpa"),
            _rec(2.2, "event_msg", _usage(100, 0, 5, 0)),
            _out(3, "c1", "x"),
            _rec(3.5, "event_msg", {"type": "mcp_tool_call_begin", "call_id": "c2", "invocation": {"tool": "read_doc"}}),
            _out(4, "c2", "x"),
            _call(5, "read_doc", {"a": 3}, "c3", "mcp__sherpa"),  # トークンの記録が無い往復
            _out(6, "c3", "x"),
            _rec(10, "response_item", {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "z"}]}),
            _rec(10.1, "event_msg", _usage(300, 0, 7, 0)),
            _rec(10.2, "event_msg", _usage(400, 0, 8, 0))]
    a = _first(tmp_path, recs)
    assert [(r["wait_s"], r["input_tokens"]) for r in a["rounds"]] == [(2, 100), (1, None), (4, 300), (None, 400)]
    assert all(r["wait_s"] is None or r["wait_s"] >= 0 for r in a["rounds"])


def test_negative_wait_clamped_and_replayed_token_count_skipped(tmp_path):
    same = _usage(100, 0, 5, 0)
    recs = [_rec(0, "event_msg", {"type": "task_started"}), _call(1, "read_doc", {}, "c1"), _rec(1.1, "event_msg", same),
            _out(10, "c1", "x"), _call(9, "read_doc", {"b": 1}, "c2"),
            _rec(20, "event_msg", {"type": "task_started"}), _rec(20.1, "event_msg", same)]
    res = tm.analyze_conversation(_write(tmp_path, recs))
    assert res["attempts"][0]["rounds"][1]["wait_s"] == 0
    assert res["attempts"][1]["rounds"] == []


def test_shell_programs_per_stage_and_code_mode(tmp_path):
    recs = [_rec(0, "event_msg", {"type": "task_started"}),
            _call(1, "exec_command", {"cmd": "cd /MARK_PATH && rg MARK_ARG x | head -3"}, "c1"), _out(2, "c1", "x"),
            _call(3, "exec_command", {"cmd": ["bash", "script.sh", "rg"]}, "c2"), _out(4, "c2", "x"),
            _call(5, "exec_command", {"cmd": ["bash", "-lc", "cat MARK_ARG"]}, "c3"), _out(6, "c3", "x"),
            _rec(7, "response_item", {"type": "custom_tool_call", "name": "exec", "call_id": "c4",
                                      "input": 'const r = await tools.exec_command({"cmd": "sed -n 1p MARK_ARG"});'}),
            _out(8, "c4", "x")]
    a = _first(tmp_path, recs)
    assert a["shell"]["programs"] == {"cd": 1, "rg": 1, "head": 1, "bash": 1, "cat": 1, "sed": 1}


def test_repeat_hash_normalizes_arguments(tmp_path):
    def end(sec, cid, args):
        return _rec(sec, "event_msg", {"type": "mcp_tool_call_end", "call_id": cid, "duration": {"secs": 1, "nanos": 0},
                                       "invocation": {"tool": "read_doc", "arguments": args}})
    recs = [_rec(0, "event_msg", {"type": "task_started"}),
            end(1, "e1", {"a": 1, "b": 2}), end(2, "e2", {"b": 2, "a": 1}),
            {"timestamp": _ts(3), "type": "response_item", "payload": {"type": "function_call", "name": "list_docs",
             "arguments": '{"a":1,"b":2}', "call_id": "f1"}},
            {"timestamp": _ts(4), "type": "response_item", "payload": {"type": "function_call", "name": "list_docs",
             "arguments": '{"b":2,"a":1}', "call_id": "f2"}}]
    assert _first(tmp_path, recs)["repeat_calls"] == 2


def test_continuation_by_prefix_and_start_order(tmp_path):
    def user(sec, text):
        return _rec(sec, "response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]})
    d = _write(tmp_path, [_rec(100, "event_msg", {"type": "task_started"}), user(101, "新しい質問 MARK_QUESTION"),
                          _rec(110, "event_msg", {"type": "task_started"}), user(111, "続けてください。MARK_QUESTION"),
                          _rec(120, "event_msg", {"type": "task_started"}), user(121, "別の質問 MARK_QUESTION")])
    _write_thread(d, "rollout-0.jsonl", {"id": "t0"}, [_rec(50, "event_msg", {"type": "task_started"}), user(51, "最初 MARK_QUESTION")])
    res = tm.analyze_conversation(d)
    assert [a["continuation"] for a in res["attempts"]] == [False, False, True, False]
    out = _run([str(d)]) + _run([str(d), "--table"])
    assert "MARK_QUESTION" not in out and "続けてください" not in out


def test_code_mode_mcp_events_do_not_touch_waits(tmp_path):
    def ev(sec, typ, cid):
        return _rec(sec, "event_msg", {"type": typ, "call_id": cid, "invocation": {"tool": "read_doc", "arguments": {"c": cid}},
                                       "duration": {"secs": 1, "nanos": 0}})
    recs = [_rec(0, "event_msg", {"type": "task_started"}),
            _rec(2, "response_item", {"type": "custom_tool_call", "name": "exec", "call_id": "x", "input": "js"}),
            ev(3, "mcp_tool_call_begin", "m1"), ev(4, "mcp_tool_call_end", "m1"),
            ev(5, "mcp_tool_call_begin", "m2"), ev(6, "mcp_tool_call_end", "m2"),
            _out(7, "x", "ok"),
            _rec(9, "response_item", {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "z"}]})]
    a = _first(tmp_path, recs)
    assert [r["wait_s"] for r in a["rounds"]] == [2, 2] and a["tool_calls"] == {"read_doc": 2} and a["code"]["calls"] == 1


def test_continuation_prefixes_and_first_attempt(tmp_path):
    def user(sec, text):
        return _rec(sec, "response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]})
    texts = ["調査台帳の仕様は？", "資料とソースを調べてから答えてください。まだ", "調査台帳を ledger_manifest_set と", "調査台帳に未完了の項目があります。", "調査台帳の話"]
    recs = []
    for i, t in enumerate(texts):
        recs += [_rec(10 * i, "event_msg", {"type": "task_started"}), user(10 * i + 1, t)]
    res = tm.analyze_conversation(_write(tmp_path, recs))
    assert [a["continuation"] for a in res["attempts"]] == [False, True, True, True, False]


def test_broken_duration_is_ignored(tmp_path):
    def end(sec, cid, dur):
        return _rec(sec, "event_msg", {"type": "mcp_tool_call_end", "call_id": cid, "invocation": {"tool": "read_doc"}, "duration": dur})
    recs = [_rec(0, "event_msg", {"type": "task_started"}), end(1, "a", {}), end(2, "b", {"secs": "bad"}),
            end(3, "c", {"secs": 1e308}), end(4, "d", {"secs": -5, "nanos": 0}), end(5, "e", {"secs": 2, "nanos": 0})]
    a = _first(tmp_path, recs)
    assert a["tool_ms_sum"] == 2000 and a["tool_ms_max"] == 2000


def test_find_all_survives_oserror(tmp_path, monkeypatch):
    def boom(self, pattern):
        raise OSError("denied")
    monkeypatch.setattr(Path, "glob", boom)
    assert tm._find_all(tmp_path) == ([], {})


def _item_mcp(sec, item_id, tool):
    return _rec(sec, "event_msg", {"type": "item_completed", "item": {
        "type": "McpToolCall", "id": item_id, "server": "sherpa", "tool": tool, "arguments": {"a": 1}, "status": "completed",
        "result": {"content": [{"type": "text", "text": "{}"}], "isError": False}, "duration": {"secs": 1, "nanos": 0}}})


def test_code_mode_inner_tools_come_from_item_completed_and_exec_is_code_not_shell(tmp_path):
    recs = [_rec(0, "event_msg", {"type": "task_started"}),
            _rec(1, "response_item", {"type": "custom_tool_call", "name": "exec", "call_id": "x", "input": "js"}),
            _item_mcp(2, "exec-a", "list_docs"), _item_mcp(3, "exec-b", "read_doc"), _item_mcp(4, "exec-c", "read_doc"),
            _out(5, "x", "ok")]
    a = _first(tmp_path, recs)
    assert a["tool_calls"] == {"list_docs": 1, "read_doc": 2} and a["tool_call_total"] == 3
    assert a["code"]["calls"] == 1 and a["shell"]["calls"] == 0


def test_direct_calls_and_item_completed_with_same_id_count_once(tmp_path):
    recs = [_rec(0, "event_msg", {"type": "task_started"})]
    for i in range(3):
        recs += [_call(1 + i * 3, "read_doc", {"a": 1}, f"k{i}", ns="mcp__sherpa"), _item_mcp(2 + i * 3, f"k{i}", "read_doc"),
                 _out(3 + i * 3, f"k{i}", "{}")]
    recs += [_call(20, "exec_command", {"cmd": "rg x"}, "s1"), _out(21, "s1", "Exit code: 0")]
    a = _first(tmp_path, recs)
    assert a["tool_calls"] == {"read_doc": 3, "exec_command": 1} and a["tool_call_total"] == 4
    assert a["shell"]["calls"] == 1 and a["code"]["calls"] == 0
