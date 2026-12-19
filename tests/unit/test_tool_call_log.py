"""道具の呼び出しの記録（プロセスごとのファイル → ターンの終わりに 1 本・親か子か・サーバーのログ）の契約。"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")
os.environ["SHERPA_MCP_WORLD"] = "v1"
os.environ.pop("SHERPA_MCP_SCOPE", None)

from sherpa import mcp_server as M  # noqa: E402
from sherpa import tool_call_log as T  # noqa: E402
from sherpa.providers.codex import call_log as CL  # noqa: E402

TURN = "turn-aaa"


def _row(proc, seq, tool, ts, *, turn=TURN, attempt=1, **extra):
    return {"v": 1, "turn": turn, "conv": "7", "attempt": attempt, "proc": proc, "seq": seq,
            "call_id": f"{proc}:{seq}", "ts": ts, "tool": tool, "status": "ok", "ms": 1, **extra}


def _write(directory: Path, name: str, rows, raw_tail: str = "") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows) + raw_tail,
                                  encoding="utf-8")


def test_parent_and_child_write_at_once_without_mixing_and_merge_in_time_order(tmp_path):
    writers = [T.CallLogWriter(tmp_path, pid=100 + i) for i in range(3)]

    def _go(w):
        for _ in range(200):
            seq = w.next_seq()
            assert w.append(_row(w.pid, seq, "ripgrep_search", 1000 + seq, args={"query": "税率" * 50}))

    threads = [threading.Thread(target=_go, args=(w,)) for w in writers]
    [t.start() for t in threads]
    [t.join() for t in threads]
    merged = T.merge_call_logs(tmp_path, TURN)
    assert len(merged.rows) == 600 and merged.missing == 0
    assert [(r["ts"], r["proc"], r["seq"]) for r in merged.rows] == sorted(
        (r["ts"], r["proc"], r["seq"]) for r in merged.rows)


def test_merge_ignores_other_turns_dedups_and_counts_what_is_lost(tmp_path):
    _write(tmp_path, "calls-1-1.jsonl",
           [_row(1, 1, "read_doc", 1.0), _row(1, 1, "read_doc", 1.0), _row(1, 2, "read_doc", 2.0),
            _row(1, 4, "read_doc", 4.0)],
           raw_tail='{"v": 1, "turn": "turn-aaa", "proc": 1, "seq": 3, "tool": "re')  # 途中で切れた行（通し番号 3）
    _write(tmp_path, "calls-9-1.jsonl", [_row(9, 1, "read_doc", 2.0, turn="other")])
    (tmp_path / "calls-2-1.jsonl").write_bytes(b"\xff\xfe broken\n")
    (tmp_path / "calls-3-1.jsonl").symlink_to(tmp_path / "nowhere")
    merged = T.merge_call_logs(tmp_path, TURN)
    assert [r["call_id"] for r in merged.rows] == ["1:1", "1:2", "1:4"]
    assert merged.foreign_rows == 1 and merged.duplicate_rows == 1
    assert merged.broken_lines == 2 and merged.unreadable_files == 1
    assert merged.seq_gaps == 0  # 通し番号 3 は壊れた行から拾えるので抜けと二重に数えない
    assert merged.missing == 3


def test_parent_is_the_process_whose_calls_match_the_parent_events(tmp_path):
    _write(tmp_path, "calls-1-1.jsonl", [_row(1, 1, "ripgrep_search", 1.0), _row(1, 2, "read_doc", 3.0)])
    _write(tmp_path, "calls-2-1.jsonl", [_row(2, 1, "graph_impact", 2.0)])
    merged = T.merge_call_logs(tmp_path, TURN)
    T.assign_roles(merged, {1: ["ripgrep_search", "read_doc"]})
    assert {r["proc"]: r["role"] for r in merged.rows} == {1: "parent", 2: "undetermined"}

    # 同じ並びのプロセスが 2 つあって決められないとき・合うものがいないときは全部判定不能
    _write(tmp_path, "calls-3-1.jsonl", [_row(3, 1, "ripgrep_search", 4.0), _row(3, 2, "read_doc", 5.0)])
    twin = T.merge_call_logs(tmp_path, TURN)
    T.assign_roles(twin, {1: ["ripgrep_search", "read_doc"]})
    assert {r["role"] for r in twin.rows} == {"undetermined"}
    T.assign_roles(twin, {1: ["glob_search"]})
    assert {r["role"] for r in twin.rows} == {"undetermined"}


def test_calls_the_parent_did_not_see_finish_are_not_counted_as_a_child(tmp_path):
    """止めたなどで親の完了の通知が欠けた呼び出しを、撤去した下調べ役（子）に数えない。"""
    _write(tmp_path, "calls-1-1.jsonl", [_row(1, 1, "read_doc", 1.0)])
    merged = T.merge_call_logs(tmp_path, TURN)
    T.assign_roles(merged, {})
    assert [r["role"] for r in merged.rows] == ["undetermined"]
    assert [(t["tool"], t["role"]) for t in T.tool_totals(merged)] == [("read_doc", "undetermined")]


def test_mcp_entry_records_one_line_per_call_and_keeps_response_and_records_names_without_bodies(tmp_path, monkeypatch):
    monkeypatch.setenv(T.ENV_DIR, str(tmp_path))
    monkeypatch.setenv("SHERPA_MCP_TURN_ID", TURN)
    monkeypatch.setenv("SHERPA_MCP_CONVERSATION_ID", "7")
    monkeypatch.setenv("SHERPA_MCP_ATTEMPT_NO", "2")
    monkeypatch.setattr(M.mcp_context.DEFAULT, "call_log_writer", None)
    hits = [{"doc_id": "a.md", "line": 3, "text": "x"}, {"doc_id": "server.pem", "line": 1, "text": "y"}]
    def _run(*a, **kw):
        M.tool_dispatch.hit_state._set_hit_ranks([1, 2])
        return ({"hits": hits, "truncated": False}, set(), [], [])

    monkeypatch.setattr(M.tool_dispatch, "run_tool", _run)
    resp = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "ripgrep_search", "arguments": {"query": "TAX"}}})
    assert json.loads(resp["result"]["content"][0]["text"])["hits"] == hits  # 応答は変わらない
    merged = T.merge_call_logs(tmp_path, TURN)
    (row,) = merged.rows
    assert (row["tool"], row["attempt"], row["conv"], row["status"], row["count"]) == (
        "ripgrep_search", 2, "7", "ok", 2)
    assert row["call_id"] == f"{os.getpid()}:1" and row["args"] == {"query": "TAX"}
    assert row["docs"] == [{"doc": "a.md", "range": "3", "rank": 1}, {"doc": "server.pem", "range": "1", "rank": 2}]
    assert "docs_hidden" not in row
    assert '"text"' not in (next(tmp_path.glob("calls-*.jsonl"))).read_text(encoding="utf-8")


def _mcp_calls(tmp_path, monkeypatch, calls):
    monkeypatch.setenv(T.ENV_DIR, str(tmp_path))
    monkeypatch.setenv("SHERPA_MCP_TURN_ID", TURN)
    monkeypatch.setattr(M.mcp_context.DEFAULT, "call_log_writer", None)
    ran = []

    def _run(name, args, *a, **kw):
        ran.append(args)
        return ({"hits": [{"doc_id": "a.md", "line": len(ran), "text": "x"}]}, set(), [], [])

    monkeypatch.setattr(M.tool_dispatch, "run_tool", _run)
    bodies = []
    for name, args in calls:
        resp = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
        bodies.append(json.loads(resp["result"]["content"][0]["text"]))
    return bodies, ran, T.merge_call_logs(tmp_path, TURN)


def test_the_same_call_three_times_returns_real_results_and_the_log_says_which_time(tmp_path, monkeypatch):
    bodies, ran, merged = _mcp_calls(tmp_path, monkeypatch, [("ripgrep_search", {"query": "TAX"})] * 3)
    assert [b["hits"][0]["line"] for b in bodies] == [1, 2, 3] and len(ran) == 3
    assert [r["repeat"] for r in merged.rows] == [1, 2, 3]
    assert all("args_key" not in r for r in merged.rows)
    route, _ = T.route_rows(merged)
    assert [r.get("repeat") for r in route] == [None, 2, 3]
    assert "TAX" not in "".join(json.loads(x).get("args_key", "") for x in
                                next(tmp_path.glob("calls-*.jsonl")).read_text(encoding="utf-8").splitlines())


def _turn_limits(merged) -> dict:
    from sherpa.providers.codex import turn_finish as TF
    st = SimpleNamespace(_auto_continue_count=0, _plain=False, _graph_schema_era_error=None,
                         _mcp_tool_result_clipped=0, _mcp_total_budget_hit=False, _mcp_search_truncated=0,
                         _mcp_tool_calls_exhausted=False, call_log=merged, _limits_merged=False)
    env: dict = {}
    TF._merge_limits(st, env, [])
    return env.get("limits") or {}


def test_a_turn_with_the_same_call_three_times_counts_two_repeated_calls(tmp_path, monkeypatch):
    _, _, merged = _mcp_calls(tmp_path, monkeypatch, [("ripgrep_search", {"query": "TAX"})] * 3)
    assert _turn_limits(merged)["repeated_tool_call"] == 2


def test_calls_the_window_did_not_run_because_it_was_busy_are_not_counted_as_repeated(tmp_path):
    from sherpa.mcp_http import limits
    assert T.BUSY_ERROR == limits.BUSY_ERROR
    rows = [_row(1, i + 1, "ripgrep_search", float(i), args_key="k1", **extra) for i, extra in enumerate(
        [{}, {"status": "error", "error_kind": T.BUSY_ERROR}, {}, {"status": "error", "error_kind": T.BUSY_ERROR}])]
    _write(tmp_path, "calls-1-1.jsonl", rows)
    merged = T.merge_call_logs(tmp_path, TURN)
    assert [r.get("repeat") for r in merged.rows] == [1, None, 2, None]
    assert _turn_limits(merged)["repeated_tool_call"] == 1


def test_a_rerun_after_the_pool_child_died_is_not_counted_as_repeated(tmp_path):
    from sherpa.mcp_http import limits
    assert T.POOL_FAILED_ERROR == limits.POOL_FAILED_ERROR
    failed = {"status": "error", "error_kind": "tool_exception", "exception_code": T.POOL_FAILED_ERROR}
    rows = [_row(1, i + 1, "ripgrep_search", float(i), args_key="k1", **extra) for i, extra in enumerate([failed, {}])]
    _write(tmp_path, "calls-1-1.jsonl", rows)
    merged = T.merge_call_logs(tmp_path, TURN)
    assert [r.get("repeat") for r in merged.rows] == [None, 1]
    assert _turn_limits(merged).get("repeated_tool_call", 0) == 0


@pytest.mark.parametrize("busy_first,repeated", [(["busy", "ran"], 0), (["busy", "ran", "ran"], 1)])
def test_a_rerun_after_a_busy_call_is_the_first_real_call(tmp_path, busy_first, repeated):
    rows = [_row(1, i + 1, "ripgrep_search", float(i), args_key="k1",
                 **({"status": "error", "error_kind": T.BUSY_ERROR} if kind == "busy" else {}))
            for i, kind in enumerate(busy_first)]
    _write(tmp_path, "calls-1-1.jsonl", rows)
    merged = T.merge_call_logs(tmp_path, TURN)
    assert [r.get("repeat") for r in merged.rows] == [None] + list(range(1, len(busy_first)))
    assert _turn_limits(merged).get("repeated_tool_call", 0) == repeated


def test_only_key_order_is_ignored_and_any_other_difference_is_another_call(tmp_path, monkeypatch):
    calls = [("read_doc", {"doc_id": "a.md", "start_line": 1}), ("read_doc", {"start_line": 1, "doc_id": "a.md"}),
             ("read_doc", {"doc_id": "a.md", "start_line": 2}), ("read_doc", {"doc_id": "A.md", "start_line": 1}),
             ("read_doc", {"doc_id": "a.md"}),
             ("read_doc", {"doc_id": "a.md", "start_line": "1"}), ("read_around", {"doc_id": "a.md", "line": 1})]
    _, ran, merged = _mcp_calls(tmp_path, monkeypatch, calls)
    assert len(ran) == len(calls)
    assert [r["repeat"] for r in merged.rows] == [1, 2, 1, 1, 1, 1, 1]


def test_server_log_has_one_key_value_line_per_call_without_sensitive_names_and_diag_masks_it():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "checks"))
    import collect_diagnostics as D

    row = _row(5, 1, "read_doc", 1.0, role="parent", count=1,
               args={"query": "請求 締め", "range": "シート1!A1:C9", "doc": "顧客/請求書.xlsx"},
               docs=[{"doc": "顧客/請求書.xlsx", "range": "10-20"}, {"doc": "server.pem"}])
    st = SimpleNamespace(turn_uid=TURN)
    line = CL._call_line(st, SimpleNamespace(conversation_id=7), row)
    assert line.startswith("tool_call conv=7 turn=turn-aaa attempt=1 call=5:1 role=parent tool=read_doc")
    assert 'query="請求 締め"' in line and 'range="シート1!A1:C9"' in line
    assert line.endswith("doc=顧客/請求書.xlsx@10-20, server.pem")
    masked = D._mask_body(line)
    for secret in ("請求", "シート1", "顧客"):
        assert secret not in masked
    assert "query=<masked>" in masked and "range=<masked>" in masked




def test_route_found_docs_and_totals_from_merged_calls_without_sensitive_names_or_unsearched_listing(tmp_path):
    rows = [
        _row(1, 1, "ripgrep_search", 1.0, count=3, ms=5, role="parent", args={"query": "税率"},
             docs=[{"doc": "a.md", "range": "3"}, {"doc": "b.md", "range": "7"}, {"doc": "c.md", "range": "1"}],
             docs_hidden=1),
        _row(1, 2, "es_search", 2.0, count=1, ms=7, role="parent", args={"query": "端数"}, docs=[{"doc": "a.md", "range": "9"}]),
        _row(1, 3, "read_doc", 3.0, role="parent", args={"doc": "b.md", "range": "1 行目から"}, docs=[{"doc": "b.md", "range": "1-40"}]),
        _row(1, 4, "list_docs", 4.0, count=9, role="parent", docs=[{"doc": "z.md"}]),
        _row(2, 1, "ripgrep_search", 5.0, count=0, status="error", role="undetermined", error_kind="timeout"),
    ]
    _write(tmp_path, "calls-1-1.jsonl", rows[:4])
    _write(tmp_path, "calls-2-1.jsonl", rows[4:])
    merged = T.merge_call_logs(tmp_path, TURN)

    found, hidden, omitted = T.found_docs(merged, T.opened_docs(merged))
    assert [e["doc"] for e in found] == ["a.md", "b.md", "c.md"]  # 検索語が多い順→ヒット数順→最初に見つかった順。一覧の z.md は対象外
    assert found[0]["queries"] == ["税率", "端数"] and found[0]["lines"] == [3, 9]
    assert [e["opened"] for e in found] == [False, True, False] and hidden == 1 and omitted == 0

    route, route_omitted = T.route_rows(merged)
    assert len(route) == 5 and route_omitted == 0 and route[0]["query"] == "税率" and route[0]["docs_hidden"] == 1
    assert route[2]["docs"] == [{"doc": "b.md", "range": "1-40"}]

    totals = {(t["tool"], t["role"]): t for t in T.tool_totals(merged)}
    assert totals[("ripgrep_search", "parent")]["found"] == 3 and totals[("ripgrep_search", "parent")]["errors"] == 0
    assert totals[("ripgrep_search", "undetermined")]["errors"] == 1 and totals[("es_search", "parent")]["ms"] == 7

    # 回答の found_docs: 開かれた資料と「参照した資料」に挙がった資料は入らない
    st = SimpleNamespace(call_log=merged, _mcp_read_docs=[])
    assert CL.found_docs_for_answer(st, [[["c.md"], ["x.md"]]]) == ([{"path": "a.md"}], 1, 0)


def test_referenced_docs_merge_ranges_and_mark_unopened_office_only():
    assert CL.merge_line_ranges(["12-40", "30-50", "51", "5", "x", "9-3"]) == [(5, 5), (12, 51)]
    rows = [
        {"tool": "read_doc", "status": "ok", "docs": [{"doc": "a.md", "range": "1-10"}, {"doc": "b.xlsx", "range": "?"}]},
        {"tool": "read_around", "status": "ok", "docs": [{"doc": "a.md", "range": "11-20"}]},
        {"tool": "read_doc", "status": "error", "docs": [{"doc": "z.md", "range": "1-2"}]},
    ]
    merged = SimpleNamespace(rows=rows, missing=0)
    st = SimpleNamespace(call_log=merged, _mcp_read_docs=["c.docx"])
    out, more = CL.referenced_docs_for_answer(st, ["a.md", "b.xlsx", "c.docx", "d.pdf", "e.md", "z.md"])
    by = {r["path"]: r for r in out}
    assert more == 0 and by["a.md"]["ranges"] == [[1, 20]] and not by["a.md"]["unopened"]
    assert not by["b.xlsx"]["unopened"] and not by["c.docx"]["unopened"]  # 開いた記録がある
    assert by["d.pdf"]["unopened"] is True and by["e.md"]["unopened"] is False and by["z.md"]["ranges"] == []
    # 記録が欠けているときは断定しない
    st2 = SimpleNamespace(call_log=SimpleNamespace(rows=rows, missing=1), _mcp_read_docs=[])
    assert CL.referenced_docs_for_answer(st2, ["d.pdf"])[0][0]["unopened"] is False


def test_search_rows_keep_rank_via_and_score_and_show_in_download_table(tmp_path):
    from sherpa import investigation_record_render as R

    body = {"mode_used": "hybrid", "hits": [
        {"doc_id": "secret.pem", "line": 1, "keyword_match": True},
        {"doc_id": "a.md", "line": 3, "keyword_match": False},
        {"doc_id": "b.md", "line": 5, "keyword_match": True}]}
    out = T.summarize_result("es_search", {}, body, False, {}, scores=[0.9, 0.81234, 0.5], ranks=[1, 2, 3])
    assert out["mode"] == "hybrid" and "docs_hidden" not in out
    assert out["docs"] == [{"doc": "secret.pem", "range": "1", "rank": 1, "score": 0.9, "via": "keyword"},
                           {"doc": "a.md", "range": "3", "rank": 2, "score": 0.8123, "via": "vector"},
                           {"doc": "b.md", "range": "5", "rank": 3, "score": 0.5, "via": "keyword"}]
    kw = T.summarize_result("es_search", {}, {"mode_used": "keyword", "hits": [{"doc_id": "a.md", "line": 1}]}, False, {})
    assert kw["docs"][0]["via"] == "keyword_only_search" and "score" not in kw["docs"][0]
    rg = T.summarize_result("ripgrep_search", {}, {"hits": [{"doc_id": "a.md", "line": 1}]}, False, {},
                           ranks=[1])
    assert rg["docs"] == [{"doc": "a.md", "range": "1", "rank": 1}] and "mode" not in rg

    d = tmp_path / "calls"
    _write(d, "calls-1-1.jsonl", [_row(1, 1, "es_search", 1.0, args={"query": "q"}, **out)])
    merged = T.merge_call_logs(str(d), TURN)
    route, _ = T.route_rows(merged)
    assert route[0]["mode"] == "hybrid" and route[0]["docs"][1]["rank"] == 2
    text = "\n".join(R._calls_section({"calls": 1, "route": route, "found": []}))
    assert "a.md 3（#2・ベクトル・0.8123）" in text


def test_record_rows_and_route_keep_degrade_deadline_outer_clip_and_pool_failure_marks(tmp_path, monkeypatch):
    from sherpa.mcp_http.pool import PoolFailure

    monkeypatch.setenv(T.ENV_DIR, str(tmp_path))
    monkeypatch.setenv("SHERPA_MCP_TURN_ID", TURN)
    monkeypatch.setenv("SHERPA_MCP_ATTEMPT_NO", "1")
    monkeypatch.setenv("SHERPA_MCP_TOOL_BUDGET_BYTES", "2000")
    monkeypatch.setattr(M.mcp_context.DEFAULT, "call_log_writer", None)
    results = {
        "es_search": {"hits": [], "mode_used": "keyword", "degrade_reason": "embedding_not_configured"},
        "ripgrep_search": {"hits": [{"doc_id": "a.md", "line": 1}], "truncated": True, "deadline_exceeded": True},
        "doc_outline": {"outline": ["見出し" * 50] * 40},
        "read_doc": {"text": "x", "start_line": 1, "end_line": 1},
    }

    def _run(name, *a, **kw):
        if name == "glob_search":
            raise M.grep_tool.GrepDeadlineExceeded()
        if name == "file_head":
            raise PoolFailure("x")
        return results[name], set(), [], []

    monkeypatch.setattr(M.tool_dispatch, "run_tool", _run)
    sent = {}
    for i, (name, args) in enumerate([("es_search", {"query": "q"}), ("ripgrep_search", {"query": "r"}),
                                      ("glob_search", {"pattern": "*.md"}), ("doc_outline", {"doc_id": "b.md"}),
                                      ("read_doc", {"doc_id": "c.md"}), ("file_head", {"doc_id": "d.md"})], 1):
        try:
            resp = M.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args}})
            sent[name] = json.loads(resp["result"]["content"][0]["text"])
        except PoolFailure:
            pass
    assert sent["es_search"] == results["es_search"] and sent["ripgrep_search"]["deadline_exceeded"] is True
    assert "outline" not in sent["doc_outline"]  # 外側の切り詰めが実際に切った

    merged = T.merge_call_logs(tmp_path, TURN)
    rows = {r["tool"]: r for r in merged.rows}
    marks = ("degrade_reason", "deadline", "outer_clipped", "exception_code")
    assert {k: rows["es_search"][k] for k in marks if k in rows["es_search"]} == {"degrade_reason": "embedding_not_configured"}
    assert {k: rows["ripgrep_search"][k] for k in marks if k in rows["ripgrep_search"]} == {"deadline": "partial"}
    assert rows["glob_search"]["error_kind"] == "tool_deadline_exceeded" and rows["glob_search"]["deadline"] == "stopped"
    assert rows["doc_outline"]["outer_clipped"] is True
    assert not any(k in rows["read_doc"] for k in marks)  # 外側で切られていない結果に印は立たない
    assert rows["file_head"]["error_kind"] == "tool_exception" and rows["file_head"]["exception_code"] == "tool_pool_failed"

    T.assign_roles(merged, {})
    sections = CL.call_record_sections(SimpleNamespace(call_log=merged, _mcp_read_docs=[]))
    route = {r["tool"]: r for r in sections["route"]}
    assert sections["outcome_marks"] is True
    assert route["es_search"]["degrade_reason"] == "embedding_not_configured"
    assert route["ripgrep_search"]["deadline"] == "partial" and route["glob_search"]["deadline"] == "stopped"
    assert route["doc_outline"]["outer_clipped"] is True and route["file_head"]["exception_code"] == "tool_pool_failed"
    assert not any(k in route["read_doc"] for k in marks)


# ===== 呼び出しの事実（facts）: 子の読み・質問・障害・打ち切りを親へ渡す =====

_SECRET_REL = "個人/秘密のメモ.txt"
_SECRET_Q = "利用者が書いた質問の文そのもの"


def _facts_rows():
    return [
        _row(1, 1, "read_doc", 1.0, ms=5000, args={"doc": "a.md"}, docs=[{"doc": "a.md", "range": "1-9"}],
             facts={"read": ["a.md"], "limits": ["tool_result_clipped"]}),
        _row(2, 1, "personal_read", 2.0, ms=1, count=1, facts={"personal_read": [_SECRET_REL]}),
        _row(2, 2, "ask_user", 3.0, ms=0, facts={"ask": {"type": "question", "prompt": _SECRET_Q, "options": []}}),
        _row(2, 3, "graph_neighbors", 4.0, ms=2, status="error", error_kind="graph_unavailable",
             args={"query": "請求"}, facts={"fault": "graph_unavailable"}),
        _row(2, 4, "xlsx_sheets", 5.0, ms=1, facts={"listed": ["b.xlsx"], "limits": ["search_truncated", "total_budget_hit"]}),
    ]


def test_call_facts_follow_the_finishing_order_and_skip_other_turns(tmp_path):
    """事実は呼び出しが終わった順（開始時刻＋かかった時間）に並べる。違うターンの行・壊れた行は取り込まない。書く所の無い種類は数えない。"""
    _write(tmp_path, "calls-1-1.jsonl", _facts_rows()[:1])
    _write(tmp_path, "calls-2-1.jsonl", _facts_rows()[1:] + [
        _row(2, 9, "read_doc", 0.5, turn="前のターン", facts={"read": ["前のターン.md"], "ask": {"prompt": "前"}})],
        raw_tail="壊れた行\n")
    facts = T.call_facts(tmp_path, TURN)
    assert facts.reads == ["a.md"] and facts.listed == ["b.xlsx"]
    assert facts.ask["prompt"] == _SECRET_Q and facts.faults == ["graph_unavailable"]
    assert facts.limits == {"tool_result_clipped": 1, "search_truncated": 1, "coverage_write_failed": 0,
                            "write_stage_refused": 0}
    late = _row(3, 1, "read_doc", 1.5, ms=10, facts={"read": ["c.md"]})   # a.md（6.0 に終わる）より先に終わった読み
    _write(tmp_path, "calls-3-1.jsonl", [late])
    assert T.call_facts(tmp_path, TURN).reads == ["c.md", "a.md"]


def test_facts_survive_the_1mb_shrink_and_are_still_absorbed(tmp_path):
    """記録が 1 MB を超えて資料名を落とした後の行も、事実の欄は残り、読みが取り込める。"""
    w = T.CallLogWriter(tmp_path, pid=9, turn=TURN, flush_at_exit=False)
    assert w.append(_row(9, 1, "read_doc", 1.0, args={"doc": "x" * (T.DETAIL_BYTES_CAP + 10)}))
    facts = {"read": ["a.md"], "fault": "es_unavailable", "limits": ["tool_result_clipped"],
             "ask": {"type": "question", "prompt": "確認", "options": []}, "personal_read": ["メモ.txt"]}
    assert w.append(_row(9, 2, "read_doc", 2.0, args={"doc": "a.md"}, docs=[{"doc": "a.md"}], facts=facts))
    merged = T.merge_call_logs(tmp_path, TURN)
    row = merged.rows[1]
    assert row["detail_dropped"] is True and "docs" not in row and "args" not in row and row["facts"] == facts
    got = T.call_facts(tmp_path, TURN)
    assert got.reads == ["a.md"] and got.faults == ["es_unavailable"] and got.ask["prompt"] == "確認"
    assert got.limits["tool_result_clipped"] == 1


def test_personal_paths_and_questions_stay_out_of_log_record_route_and_stats(tmp_path, caplog):
    """個人ファイルの相対パスと質問文は、記録の行（作業用のファイル）には入るが、サーバーのログ・調査の記録（`detail.calls`）・
    調べた経路・利用統計の材料には出ない。"""
    import logging
    _write(tmp_path, "calls-1-1.jsonl", _facts_rows())
    st = SimpleNamespace(_call_log_dir=tmp_path, turn_uid=TURN, _parent_mcp_tools={}, call_log=None, codex_home=tmp_path,
                         _tool_use=SimpleNamespace(record_unreliable=False), _mcp_http=None, _mcp_read_docs=["a.md"])
    with caplog.at_level(logging.INFO, logger="sherpa.codex"):
        CL.finalize_call_log(SimpleNamespace(conversation_id=7), st)
    assert any(r.get("facts", {}).get("personal_read") == [_SECRET_REL] for r in st.call_log.rows)   # 記録の行には入っていた
    assert "tool=personal_read" in caplog.text and "tool=ask_user" in caplog.text
    route, _ = T.route_rows(st.call_log)
    out = json.dumps([CL.call_record_sections(st), CL.call_stats(st), route], ensure_ascii=False) + caplog.text
    for secret in (_SECRET_REL, "秘密のメモ", _SECRET_Q, "facts"):
        assert secret not in out


def test_facts_in_files_past_the_file_cap_are_still_absorbed_and_stats_keep_their_cap(tmp_path):
    """記録のファイルが 64 本を超えるターンでも、後ろのファイルの読み・質問・障害は事実として取り込む。
    統計・調べた経路の側の本数の上限と欠けの数え方は変えない。"""
    n = T.MAX_FILES + 6
    for i in range(n):
        _write(tmp_path, f"calls-{1000 + i}-1.jsonl", [_row(1000 + i, 1, "ripgrep_search", float(i))])
    _write(tmp_path, f"calls-{1000 + n}-1.jsonl", [
        _row(1000 + n, 1, "read_doc", 500.0, facts={"read": ["後ろ.md"]}),
        _row(1000 + n, 2, "ask_user", 501.0, facts={"ask": {"type": "question", "prompt": "後ろの確認", "options": []}}),
        _row(1000 + n, 3, "graph_neighbors", 502.0, facts={"fault": "graph_unavailable"})])
    facts = T.call_facts(tmp_path, TURN)
    assert facts.reads == ["後ろ.md"] and facts.ask["prompt"] == "後ろの確認" and facts.faults == ["graph_unavailable"]
    merged = T.merge_call_logs(tmp_path, TURN)
    assert len(merged.rows) == T.MAX_FILES and merged.unreadable_files == n + 1 - T.MAX_FILES
    assert merged.missing == n + 1 - T.MAX_FILES


def test_facts_stop_at_the_byte_cap_with_one_warning_per_turn(tmp_path, monkeypatch, caplog):
    """事実を読む合計がバイトの上限を超えた分は読まず、黙らずにターンごとに 1 回だけ警告する。"""
    import logging
    _write(tmp_path, "calls-1-1.jsonl", [_row(1, 1, "read_doc", 1.0, facts={"read": ["前.md"]})])
    _write(tmp_path, "calls-2-1.jsonl", [_row(2, 1, "read_doc", 2.0, facts={"read": ["後.md"]})])
    monkeypatch.setattr(T, "FACTS_MAX_BYTES", (tmp_path / "calls-1-1.jsonl").stat().st_size)
    with caplog.at_level(logging.WARNING, logger="sherpa"):
        assert T.call_facts(tmp_path, "turn-cap").reads == []   # 違うターン: 読む量だけ数える
        assert T.call_facts(tmp_path, "turn-cap").reads == []
    assert len([r for r in caplog.records if "read cap reached" in r.getMessage()]) == 1
    assert T.call_facts(tmp_path, TURN).reads == ["前.md"]
