"""code_mode（exec の中から道具を呼ぶ）と直接の呼び出しが混ざった同じ記録を、数える 4 か所
（sherpa の activity・scripts の turn_timeline／conversation_trace・標準ライブラリだけの turn_metrics_anon）が
同じに数えることを 1 つの材料で確かめる。同じ呼び出しが function_call・item_completed・mcp_tool_call_end の
複数の形で並んでも 1 件、exec はコードの実行として別に数える。"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_conversation_trace as tct  # noqa: E402
from sherpa.providers.codex import activity as AC  # noqa: E402

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _ROOT / "scripts" / ("bench" if name == "turn_metrics_anon" else "reports") / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tl = _load("turn_timeline")
anon = _load("turn_metrics_anon")
_bench = importlib.util.spec_from_file_location("bench_answer_eval_metrics", _ROOT / "scripts" / "bench" / "answer_eval_metrics.py")
aem = importlib.util.module_from_spec(_bench)
sys.modules[_bench.name] = aem
_bench.loader.exec_module(aem)


def _item(sec, item_id, tool):
    return tct._ev(sec, "event_msg", {"type": "item_completed", "item": {
        "type": "McpToolCall", "id": item_id, "server": "sherpa", "tool": tool, "arguments": {}, "status": "completed",
        "result": {"content": [{"type": "text", "text": "{}"}], "isError": False},
        "duration": {"secs": 1, "nanos": 0}}})


def _code_run(sec, cid, inner):
    """exec（4 秒）の中で道具を呼ぶ。中の呼び出しは item_completed にだけ出る。"""
    return [tct._ev(sec, "response_item", {"type": "custom_tool_call", "name": "exec", "call_id": cid, "input": "js"}),
            *[_item(sec + 1 + i, f"exec-{cid}-{i}", tool) for i, tool in enumerate(inner)],
            tct._ev(sec + 4, "response_item", {"type": "custom_tool_call_output", "call_id": cid,
                                               "output": [{"type": "input_text", "text": "Script completed"}]})]


def _material(base: Path) -> Path:
    """親: コードの実行 1（中 3）＋直接の read_doc 1（3 つの形で記録）＋シェル 1。子: コードの実行 1（中 3）。"""
    d = base / "u1" / "workspace" / ".codex-sessions" / "7" / "sessions" / "2026" / "10" / "01"
    parent = [tct._ev(5, "event_msg", {"type": "task_started"}),
              *_code_run(10, "c1", ["list_docs", "read_doc", "read_doc"]),
              tct._ev(20, "response_item", {"type": "function_call", "name": "read_doc", "namespace": "mcp__sherpa",
                                            "arguments": "{}", "call_id": "k1"}),
              _item(21, "k1", "read_doc"),
              tct._ev(21, "event_msg", {"type": "mcp_tool_call_end", "call_id": "k1",
                                        "invocation": {"server": "sherpa", "tool": "read_doc", "arguments": {}},
                                        "duration": {"secs": 1, "nanos": 0},
                                        "result": {"Ok": {"content": [{"type": "text", "text": "{}"}], "isError": False}}}),
              tct._ev(22, "response_item", {"type": "function_call_output", "call_id": "k1", "output": "{}"}),
              tct._ev(30, "response_item", {"type": "function_call", "name": "exec_command", "call_id": "s1",
                                            "arguments": "{\"cmd\": \"rg x\"}"}),
              tct._ev(32, "response_item", {"type": "function_call_output", "call_id": "s1",
                                            "output": "Exit code: 0\n"})]
    tct._write(d / "rollout-parent.jsonl", {"id": "p1", "thread_source": "user"}, parent)
    tct._write(d / "rollout-child.jsonl", {"id": "c-1", "parent_thread_id": "p1", "thread_source": "subagent"},
               _code_run(40, "c9", ["es_search", "read_doc", "read_doc"]))
    return base / "u1" / "workspace" / ".codex-sessions" / "7"


def test_all_counters_agree_on_code_mode_and_duplicate_records(tmp_path):
    conv_dir = _material(tmp_path)
    parent_file = next(conv_dir.rglob("rollout-parent.jsonl"))

    # sherpa の activity: 道具 5（中 3＋read_doc 1＋シェル 1）・exec は別の行
    tools = AC._summarize_session_file(parent_file, min_epoch=None)["tools"]
    assert sum(v["calls"] for n, v in tools.items() if n != "exec") == 5 and tools["exec"]["calls"] == 1
    assert tools["read_doc"]["calls"] == 3

    # turn_timeline: 呼び出し 5・コードの実行 1・MCP の時間は 4 件×1 秒（重複した完了記録を足さない）
    res = tl.analyze(tl.read_threads(conv_dir))
    a = res["attempts"][0]
    assert (a["tool_calls"], a["code_calls"], a["mcp_ms"]) == (5, 1, 4000.0)
    assert (a["exec_ms"], a["code_ms"]) == (2000.0, 4000.0)
    assert res["children"]["tool_calls"] == 3 and res["children"]["code_calls"] == 1
    assert res["children"]["mcp_ms"] == 3000.0

    # 会話トレース: 時間の内訳・段ごとの道具の回数
    threads, _ = tct.CT.read_threads(conv_dir)
    got = tct.CT._ev.timing(threads, 0.0, 1e12)
    assert (got["tools_ms"], got["shell_ms"], got["code_ms"], got["sub_tools_ms"]) == (4000, 2000, 4000, 3000)
    out = tct.CT.build_output([tct._conv()], tct.CT.Masker(mask=False, salt=b"s" * 16), tmp_path)
    stage_lines = [ln for ln in out.splitlines() if re.search(r"段\d+ ", ln) and "道具" in ln]
    assert [re.search(r"道具 (\d+) 回", ln).group(1) for ln in stage_lines] == ["5"]   # 子のスレッドは段にも数えない

    # 標準ライブラリだけの匿名の計測: 親・子とも同じ数え方
    r = anon.analyze_conversation(conv_dir)
    at = r["attempts"][0]
    assert (at["tool_call_total"], at["code"]["calls"], at["shell"]["calls"]) == (5, 1, 1)
    assert r["children"] == {"threads": 1, "tool_calls": 3, "code_calls": 1}

    # 最初の道具の時刻: exec 自体ではなく、中の最初の道具の開始（10 秒）。task_started（5 秒）から 5 秒後
    assert at["first_tool_s"] == 5.0
    marks = aem.rollout_marks(threads)
    assert marks["first_call"] - marks["task_started"] == 5.0


def _conv_dir(base: Path, conv: str, parent: list) -> Path:
    d = base / "u1" / "workspace" / ".codex-sessions" / conv / "sessions" / "2026" / "10" / "01"
    tct._write(d / "rollout-parent.jsonl", {"id": "p1", "thread_source": "user"}, parent)
    return base / "u1" / "workspace" / ".codex-sessions" / conv


def _read_doc_call(sec, cid):
    return tct._ev(sec, "response_item", {"type": "function_call", "name": "read_doc", "namespace": "mcp__sherpa",
                                          "arguments": "{}", "call_id": cid})


def test_completion_record_before_the_call_is_still_one_call(tmp_path):
    """完了記録（item_completed・mcp_tool_call_end）が function_call より先に並んでも 1 件・時間は 1 回分・最初の道具の時刻は同じ。"""
    end = tct._ev(20, "event_msg", {"type": "mcp_tool_call_end", "call_id": "k1",
                                    "invocation": {"server": "sherpa", "tool": "read_doc", "arguments": {}},
                                    "duration": {"secs": 1, "nanos": 0},
                                    "result": {"Ok": {"content": [{"type": "text", "text": "{}"}], "isError": False}}})
    recs = {"first": [tct._ev(5, "event_msg", {"type": "task_started"}), _item(20, "k1", "read_doc"), end,
                      _read_doc_call(19, "k1")],
            "last": [tct._ev(5, "event_msg", {"type": "task_started"}), _read_doc_call(19, "k1"), _item(20, "k1", "read_doc"),
                     end]}
    seen = {}
    for name, parent in recs.items():
        conv_dir = _conv_dir(tmp_path / name, "7", parent)
        tools = AC._summarize_session_file(next(conv_dir.rglob("rollout-parent.jsonl")), min_epoch=None)["tools"]
        a = tl.analyze(tl.read_threads(conv_dir))["attempts"][0]
        threads, _ = tct.CT.read_threads(conv_dir)
        calls = tct.CT.collect_calls(threads, 0.0, 1e12)
        at = anon.analyze_conversation(conv_dir)["attempts"][0]
        marks = aem.rollout_marks(threads)
        seen[name] = ({k: v["calls"] for k, v in tools.items()}, (a["tool_calls"], a["mcp_ms"]), len(calls),
                      (at["tool_call_total"], at["first_tool_s"]), marks["first_call"] - marks["task_started"],
                      aem.call_stats(calls)[0]["read_doc"]["calls"])
    assert seen["first"] == seen["last"] == ({"read_doc": 1}, (1, 1000.0), 1, (1, 14.0), 14.0, 1)


def test_exec_alone_is_not_a_tool_and_gives_no_first_tool_time(tmp_path):
    """exec だけで中の道具を一度も呼ばないターンは、道具 0・コードの実行 1・最初の道具の時刻なし。"""
    conv_dir = _conv_dir(tmp_path, "7", [tct._ev(5, "event_msg", {"type": "task_started"}),
                                         *_code_run(7, "c1", [])])
    tools = AC._summarize_session_file(next(conv_dir.rglob("rollout-parent.jsonl")), min_epoch=None)["tools"]
    assert {k: v["calls"] for k, v in tools.items()} == {"exec": 1}
    a = tl.analyze(tl.read_threads(conv_dir))["attempts"][0]
    assert (a["tool_calls"], a["code_calls"]) == (0, 1)
    threads, _ = tct.CT.read_threads(conv_dir)
    assert aem.rollout_marks(threads)["first_call"] is None
    assert aem.call_stats(tct.CT.collect_calls(threads, 0.0, 1e12))[0] == {}
    at = anon.analyze_conversation(conv_dir)["attempts"][0]
    assert (at["tool_call_total"], at["code"]["calls"], at["first_tool_s"]) == (0, 1, None)


def test_same_call_takes_call_time_and_mcp_duration_whatever_the_record_order(tmp_path):
    """優先の規則: 呼び出しの時刻は呼び出し記録＞完了から逆算、実行時間は MCP の duration＞出力の到着からの計算。
    呼び出し 17 秒・完了 20 秒（1 秒）・出力 21 秒を、記録の並びを入れ替えても全部の写しで同じ値にする。"""
    import itertools
    call, done = _read_doc_call(17, "k1"), _item(20, "k1", "read_doc")
    out = tct._ev(21, "response_item", {"type": "function_call_output", "call_id": "k1", "output": "{}"})
    results = set()
    for i, order in enumerate(itertools.permutations([call, done, out])):
        conv_dir = _conv_dir(tmp_path / str(i), "7", [tct._ev(5, "event_msg", {"type": "task_started"}), *order])
        threads, _ = tct.CT.read_threads(conv_dir)
        calls = tct.CT.collect_calls(threads, 0.0, 1e12)
        at = anon.analyze_conversation(conv_dir)["attempts"][0]
        marks = aem.rollout_marks(threads)
        a = tl.analyze(tl.read_threads(conv_dir))["attempts"][0]
        tools = AC._summarize_session_file(next(conv_dir.rglob("rollout-parent.jsonl")), min_epoch=None)["tools"]
        results.add((len(calls), calls[0].ts - marks["task_started"], calls[0].duration_ms,
                     marks["first_call"] - marks["task_started"], at["first_tool_s"], at["tool_ms_sum"],
                     aem.call_stats(calls)[0]["read_doc"]["ms_sum"], a["tool_calls"], a["mcp_ms"], tools["read_doc"]["ms"]))
    assert results == {(1, 12.0, 1000, 12.0, 12.0, 1000, 1000, 1, 1000.0, 1000)}
