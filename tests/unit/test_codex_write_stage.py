"""書く段の柵と、回答として返せる本文が無いときの一覧。偽 codex 実行ファイル方式。
調べる時間の期限の後は窓口が道具を断り、道具を使い続ける実行は止めて書く段の文で resume し、
終わり方は選んだ本文の組（本文・状態・切れた印・出どころ）だけで決める。
"""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest
import test_codex_late_schema as L
import test_codex_plan_turn as G

from sherpa import mcp_context, path_rules, research_deadline, stop_kind, tool_call_log, tool_dispatch
from sherpa import mcp_server as M
from sherpa.mcp_context import McpContext
from sherpa.providers.codex import turn_candidates as TC
from sherpa.providers.codex import write_stage

_DOC = "4期/03_開発/01_ソース/BILLGEN.cbl"


def _cmd(i: int) -> dict:
    return {"type": "item.completed", "item": {"id": f"c{i}", "type": "command_execution", "command": "ls",
                                               "status": "completed", "exit_code": 0}}


def _read(doc: str, i: int = 1) -> dict:
    return {"type": "item.completed", "item": {"id": f"r{i}", "type": "mcp_tool_call", "server": "sherpa",
                                               "tool": "read_doc", "arguments": {"doc_id": doc},
                                               "status": "completed",
                                               "result": {"content": [{"type": "text", "text": "{}"}]}}}


def _refused(i: int) -> dict:
    return {"type": "item.completed", "item": {"id": f"x{i}", "type": "mcp_tool_call", "server": "sherpa",
                                               "tool": "glob_search", "arguments": {"name_pattern": "*.cbl"},
                                               "status": "completed",
                                               "result": {"content": [{"type": "text", "text": json.dumps(
                                                   research_deadline.refusal_body(), ensure_ascii=False)}],
                                                          "isError": True}}}


def _deadline_passed(monkeypatch):
    """調べる時間の期限を、鍵を開いた時点で過ぎたことにする。"""
    def arm(st):
        st._wall_clock_state["deadline"] = time.time() - 1
        return {research_deadline.ENV: f"{time.time() - 1:.3f}"}
    monkeypatch.setattr(write_stage, "arm", arm)


def _refused_once(monkeypatch):
    """窓口が期限で 1 回断った事実が、呼び出しの記録に残っていることにする。"""
    real = tool_call_log.call_facts

    def facts(*a, **k):
        out = real(*a, **k)
        return out._replace(limits={**out.limits, "write_stage_refused": 1})
    monkeypatch.setattr(tool_call_log, "call_facts", facts)


def _kinds(env) -> list[str]:
    return [n["kind"] for n in env.get("notices") or []]


def _notice(env, kind) -> str:
    return next(n["text"] for n in env["notices"] if n["kind"] == kind)


def _listed(env) -> bool:
    """回答の代わりに Sherpa が作った一覧を返し、失敗の印を付けたか。"""
    return write_stage.LIST_KIND in _kinds(env) and _notice(env, write_stage.LIST_KIND) == write_stage.LIST_HEADING


# ---- 柵: 止めて resume する ----

@pytest.mark.slow
def test_tools_after_the_deadline_stop_the_run_and_a_write_resume_returns_the_body(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _events, env, calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-WS", no_tools=True, extra_events=[_cmd(1), _cmd(2)]),
        G._st("TH-WS", G._final("ここまでの結果の回答です。")),
    ], "ws-resume", 33001)
    assert len(calls) == 2 and "resume" in calls[1]
    assert calls[1][-1] == write_stage.WRITE_PROMPT_SCHEMA
    assert env["body"] == "ここまでの結果の回答です。" and not _listed(env)
    assert env["limits"]["write_stage_stops"] == 1 and "write_stage" in _kinds(env)
    assert env["completion"] == "partial" and stop_kind.resolve(env) != "completed"


def test_a_run_that_ends_before_the_deadline_is_unchanged(tmp_path, monkeypatch):
    _events, env, calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-WN", G._final("一回目"), extra_events=[_cmd(1), _cmd(2)]), G._st("TH-WN", G._final("二回目")),
    ], "ws-none", 33003)
    assert len(calls) == 1 and env["body"] == "一回目" and env["completion"] == "complete"
    assert "write_stage_stops" not in (env.get("limits") or {}) and "write_stage" not in _kinds(env)


@pytest.mark.slow
def test_refused_tool_calls_also_stop_the_run(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _events, _env, calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-WR", no_tools=True, extra_events=[_refused(1), _refused(2)]),
        G._st("TH-WR", G._final("書いた回答です。")),
    ], "ws-refused", 33004)
    assert len(calls) == 2 and calls[1][-1] == write_stage.WRITE_PROMPT_SCHEMA


# ---- 一覧だけの終わり方（#1・#7・#8・#13） ----

@pytest.mark.slow
def test_a_run_that_writes_nothing_returns_the_list_of_docs_and_fails(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _events, env, calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-WL", no_tools=True, extra_events=[_read(_DOC), _cmd(1), _cmd(2)]),
        G._st("TH-WL", extra_events=[_cmd(3), _cmd(4)]),
        G._st("TH-WL", G._final("三回目は呼ばれない")),
    ], "ws-list", 33002)
    assert len(calls) == 2 and _listed(env)
    assert f"- {_DOC}" in env["body"] and env["limits"]["write_stage_stops"] == 2
    assert env["completion"] == "failed" and stop_kind.resolve(env) != "completed"


@pytest.mark.slow
def test_a_broken_structured_answer_after_the_fence_returns_the_list_and_fails(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _events, env, calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-WB", '{"status":', no_tools=True, extra_events=[_cmd(1), _cmd(2)]),
        G._st("TH-WB", '{"status":', extra_events=[_cmd(3), _cmd(4)]),
    ], "ws-broken", 33006)
    assert len(calls) == 2 and _listed(env) and env["completion"] == "failed"
    assert TC.NO_ANSWER_TEXT not in env["body"]


@pytest.mark.slow
def test_a_write_resume_that_ends_in_progress_returns_the_list_and_keeps_the_partial_text(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _events, env, calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-WP", no_tools=True, extra_events=[_cmd(1), _cmd(2)]),
        G._st("TH-WP", G._inprog("まだ調べています。受付処理は確認済みです")),
    ], "ws-inprog", 33007)
    assert len(calls) == 2 and _listed(env)
    assert env["completion"] == "failed" and stop_kind.resolve(env) != "completed"
    assert "受付処理は確認済みです" in _notice(env, "partial_followup")
    assert "受付処理" not in env["body"]


def test_one_refusal_then_an_unfinished_answer_returns_the_list_and_fails(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _refused_once(monkeypatch)
    _events, env, calls = G._t(tmp_path, monkeypatch, [G._st("TH-WI", G._inprog("まだ調べています"))],
                               "ws-refused1", 33010)
    assert len(calls) == 1 and _listed(env) and env["completion"] == "failed"


def test_a_model_answer_that_is_a_list_stays_the_answer_after_the_fence(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _refused_once(monkeypatch)
    _events, env, calls = G._t(tmp_path, monkeypatch, [G._st("TH-WE", G._final(G._LIST_ANSWER))], "ws-list-answer", 33012)
    assert len(calls) == 1 and env["body"].startswith("影響するプログラムは次の2本です。") and not _listed(env)


def test_a_final_without_a_body_after_the_fence_is_listed_as_a_failure(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _refused_once(monkeypatch)
    _events, env, calls = G._t(tmp_path, monkeypatch, [G._st("TH-WE2", G._final(""))], "ws-empty", 33016)
    assert len(calls) == 1 and _listed(env) and env["completion"] == "failed"


# ---- 窓口（#3・#11） ----

def _call(environ: dict, name: str, args: dict) -> dict:
    return M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
                    McpContext(environ))["result"]


def test_the_window_refuses_tools_after_the_deadline_but_still_takes_a_question():
    env = {"SHERPA_MCP_WORLD": "v1", "SHERPA_MCP_SCOPE_ALL": "1", research_deadline.ENV: f"{time.time() - 1:.3f}"}
    refused = _call(env, "glob_search", {"name_pattern": "*.cbl"})
    assert refused["isError"] is True
    assert json.loads(refused["content"][0]["text"]) == research_deadline.refusal_body()
    asked = _call(env, "ask_user", {"prompt": "どちらですか"})
    assert asked["isError"] is False and asked["content"][0]["text"] != research_deadline.WRITE_STAGE_TEXT
    env[research_deadline.ENV] = f"{time.time() + 600:.3f}"
    allowed = _call(env, "glob_search", {"name_pattern": "*.cbl"})
    assert research_deadline.WRITE_STAGE_TEXT not in json.dumps(allowed, ensure_ascii=False)


def test_the_window_does_not_run_a_waiting_tool_ahead_after_the_deadline(monkeypatch):
    ran = []
    monkeypatch.setattr(tool_dispatch, "run_tool", lambda *a, **k: ran.append(a) or {})
    ctx = McpContext({"SHERPA_MCP_WORLD": "v1", "SHERPA_MCP_SCOPE_ALL": "1",
                      research_deadline.ENV: f"{time.time() - 1:.3f}"})
    with mcp_context.use(ctx):
        out = M.run_tool_ahead({"name": "pdf_page_ocr", "arguments": {"doc_id": "a.pdf", "page": 1}},
                               time.monotonic() + 30, lambda: False)
    assert out is None and ran == []


def test_a_refusal_after_the_deadline_is_written_as_a_limits_fact(tmp_path):
    env = {"SHERPA_MCP_WORLD": "v1", "SHERPA_MCP_SCOPE_ALL": "1", "SHERPA_MCP_TURN_ID": "t-ws",
           mcp_context.CALL_LOG_DIR_ENV: str(tmp_path), research_deadline.ENV: f"{time.time() - 1:.3f}"}
    _call(env, "glob_search", {"name_pattern": "*.cbl"})
    assert tool_call_log.call_facts(tmp_path, "t-ws").limits["write_stage_refused"] == 1


def test_the_parent_records_refusals_and_does_not_count_the_turn_as_complete(tmp_path, monkeypatch):
    _refused_once(monkeypatch)
    _events, env, _calls = G._t(tmp_path, monkeypatch, [G._st("TH-WF", G._final("本文です。"))], "ws-fact", 33009)
    assert env["limits"]["write_stage_refused"] == 1 and env["body"] == "本文です。"
    assert env["completion"] == "partial" and "write_stage" in _kinds(env)


# ---- 固い柵の数え方（#4・#5・#6・#9・#14） ----

def test_tool_calls_that_finish_normally_after_the_deadline_do_not_stop_the_run(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _events, env, calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-WK", G._final("本文です。"), no_tools=True,
              extra_events=[_read(_DOC, 1), _read("4期/03_開発/01_ソース/TAXCALC.cbl", 2)]),
        G._st("TH-WK", G._final("二回目")),
    ], "ws-normal", 33005)
    assert len(calls) == 1 and "write_stage_stops" not in (env.get("limits") or {})


def test_a_turn_that_cannot_resume_is_not_stopped_by_the_hard_fence(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _events, env, _calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-WC", G._final("本文です。"), no_tools=True, extra_events=[_cmd(1), _cmd(2)]),
    ], "ws-noresume", None)
    assert env["body"] == "本文です。" and "write_stage_stops" not in (env.get("limits") or {})


def test_the_shaping_run_is_never_stopped_by_the_hard_fence():
    clock = {"hit": False, "deadline": time.time() - 1, "calls": 1}
    st = SimpleNamespace(_wall_clock_state=clock, _session_persistence_enabled=True, thread_id="th", resume_sid=None)
    write_stage.stop_if_due(st, _cmd(1), _cmd(1)["item"], None, threading.Lock(), {"done": False}, True)
    assert not write_stage.stopped(st) and clock["calls"] == 1


def test_a_normal_tool_call_between_refused_ones_resets_the_count(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _events, env, calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-WS2", G._final("本文です。"), no_tools=True,
              extra_events=[_refused(1), _read(_DOC), _refused(2)]),
        G._st("TH-WS2", G._final("二回目")),
    ], "ws-reset", 33008)
    assert len(calls) == 1 and "write_stage_stops" not in (env.get("limits") or {})


def test_other_tool_failures_after_the_deadline_are_not_counted_by_the_hard_fence(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    timeout = {"type": "item.completed", "item": {
        "id": "t1", "type": "mcp_tool_call", "server": "sherpa", "tool": "glob_search", "arguments": {},
        "status": "completed", "result": {"content": [{"type": "text", "text": json.dumps({"error": "tool_deadline_exceeded"})}],
                                          "isError": True}}}
    _events, env, calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-WT", G._final("本文です。"), no_tools=True, extra_events=[timeout, _cmd(1)]),
        G._st("TH-WT", G._final("二回目")),
    ], "ws-timeout", 33011)
    assert len(calls) == 1 and "write_stage_stops" not in (env.get("limits") or {})


# ---- 一覧に出す名前（#2） ----

def _listing_state(**over):
    st = SimpleNamespace(_rules=path_rules.EMPTY, sp=["4期/03_開発"], _layer=None, codex_home="/x", call_log=None,
                         _mcp_read_docs=[])
    st.__dict__.update(over)
    return st


def test_the_list_hides_sensitive_and_out_of_scope_docs_and_counts_them():
    st = _listing_state(_mcp_read_docs=["4期/03_開発/a.cbl", "4期/03_開発/.env", "4期/02_設計/b.md"])
    text = write_stage.listing(st)
    assert "- 4期/03_開発/a.cbl" in text and ".env" not in text and "b.md" not in text
    assert "ほかに 2 件" in text


def test_the_list_shows_no_names_when_the_admin_rules_could_not_be_read():
    text = write_stage.listing(_listing_state(_rules=None, _mcp_read_docs=["4期/03_開発/a.cbl"]))
    assert "a.cbl" not in text and "ほかに 1 件" in text


def test_the_list_does_not_trust_the_call_log_without_the_sandbox():
    merged = SimpleNamespace(rows=[{"tool": "read_doc", "status": "ok", "docs": [{"doc": "4期/03_開発/forged.cbl"}]}],
                             missing=0)
    text = write_stage.listing(_listing_state(codex_home=None, call_log=merged))
    assert "forged.cbl" not in text


def test_the_list_follows_the_three_scope_values():
    from sherpa import scope_sel
    outside = path_rules.Rules([path_rules.Rule("4期/01_標準", path_rules.KIND_PRIORITY, outside_scope=True)])
    docs = ["4期/03_開発/a.cbl", "4期/01_標準/std.md"]
    none_text = write_stage.listing(_listing_state(sp=[], _rules=outside, _mcp_read_docs=docs))
    assert "a.cbl" not in none_text and "std.md" not in none_text and "ほかに 2 件" in none_text
    all_text = write_stage.listing(_listing_state(sp=scope_sel.ALL, _mcp_read_docs=docs))
    assert "- 4期/03_開発/a.cbl" in all_text and "- 4期/01_標準/std.md" in all_text
    part_text = write_stage.listing(_listing_state(sp=["4期/03_開発"], _rules=outside, _mcp_read_docs=docs))
    assert "- 4期/03_開発/a.cbl" in part_text and "- 4期/01_標準/std.md" in part_text


# ---- 本文の組（#12・#15〜#19） ----

def test_a_final_answer_cut_before_its_closing_brace_keeps_its_body(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _refused_once(monkeypatch)
    _events, env, _calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-WCUT", '{"status":"final","answer":"原因は設定値です。","next_step":null', no_tools=True),
    ], "ws-cut", 33013)
    assert env["body"] == "原因は設定値です。" and not _listed(env) and "truncated" in _kinds(env)


def test_a_later_cut_final_wins_over_an_earlier_in_progress_answer(tmp_path, monkeypatch):
    _refused_once(monkeypatch)
    _events, env, calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-WLATE", G._inprog("まず受付処理を読みます")),
        G._st("TH-WLATE", '{"status":"final","answer":"影響は集計処理だけです。","next_step":null'),
    ], "ws-later", 33014)
    assert len(calls) >= 2 and env["body"] == "影響は集計処理だけです。" and not _listed(env)


def test_late_schema_keeps_the_investigated_body_when_the_shaping_breaks(tmp_path, monkeypatch):
    _refused_once(monkeypatch)
    env, calls = L._go(tmp_path, monkeypatch, [L._investigate("TH-WLS1"), L._shape("TH-WLS1", '{"status":')],
                       "ws-late-keep")
    assert len(calls) == 2 and env["body"] == L._BODY and not _listed(env)


def test_late_schema_does_not_take_a_kept_in_progress_body_as_the_answer(tmp_path, monkeypatch):
    _refused_once(monkeypatch)
    env, _calls = L._go(tmp_path, monkeypatch, [
        L._investigate("TH-WLS2", G._inprog("まだ調べています。")), L._shape("TH-WLS2", '{"status":')],
        "ws-late-inprog")
    assert _listed(env) and env["completion"] == "failed"


def test_late_schema_does_not_put_a_kept_in_progress_body_into_the_shaped_final(tmp_path, monkeypatch):
    _refused_once(monkeypatch)
    env, calls = L._go(tmp_path, monkeypatch, [
        L._investigate("TH-WLS3", G._inprog("まだ調べています。")),
        L._shape("TH-WLS3", L._shape_json("final", "まとめた回答です。"))], "ws-late-shape")
    assert calls[1][-1].startswith(L.LS.SHAPE_PROMPT_FULL)
    assert env["body"] == "まとめた回答です。" and "まだ調べています" not in env["body"] and not _listed(env)


def test_plan_references_added_to_an_in_progress_answer_do_not_make_it_an_answer(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _refused_once(monkeypatch)
    _events, env, _calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-WPLAN", G._inprog("まだ調べています"), plan_md=G._PLAN_SHORT, no_tools=True),
    ], "ws-plan", 33015, env={"style": "plan_main"})
    assert _listed(env) and env["completion"] == "failed"


# ---- 1 巡目: 候補の選び方と終わり方 ----

_CLAIM = {"id": "c-old", "status": "unknown", "text": "途中の主張です。", "evidence_refs": [], "reason": "",
          "reason_code": "unexplored"}


def test_an_old_in_progress_answer_is_not_complete_when_the_shaping_final_is_empty(tmp_path, monkeypatch):
    env, _calls = L._go(tmp_path, monkeypatch, [
        L._investigate("TH-R1-1", G._inprog("途中です。受付処理を読みました")),
        L._shape("TH-R1-1", L._shape_json("final", ""))], "r1-empty-shape")
    assert env["completion"] != "complete" and _listed(env)
    assert "受付処理を読みました" in _notice(env, "partial_followup")


def test_a_plan_with_an_empty_conclusion_is_not_an_answer(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _refused_once(monkeypatch)
    plan = G._PLAN_SHORT.replace("短い結論です [a]。\n", "")
    _events, env, _calls = G._t(tmp_path, monkeypatch, [G._st("TH-R1-3", plan_md=plan, no_tools=True)],
                                "r1-plan-empty", 33101, env={"style": "plan_main"})
    assert _listed(env) and env["completion"] == "failed"


def test_a_later_cut_final_does_not_carry_the_claims_of_an_earlier_in_progress_answer(tmp_path, monkeypatch):
    inprog = json.dumps({"status": "in_progress", "answer": "まず受付処理を読みます", "next_step": "読む",
                         "claims": [_CLAIM]}, ensure_ascii=False)
    _events, env, _calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-R1-5", inprog),
        G._st("TH-R1-5", '{"status":"final","answer":"影響は集計処理だけです。","next_step":null'),
    ], "r1-claims", 33102)
    assert env["body"] == "影響は集計処理だけです。"
    assert "c-old" not in json.dumps(env.get("data") or {}, ensure_ascii=False)


def test_a_cut_final_after_the_tool_zero_nudge_wins_over_the_rejected_final(tmp_path, monkeypatch):
    _events, env, calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-R1-7", G._final("調べる前の回答です。"), no_tools=True),
        G._st("TH-R1-7", G._inprog("資料を読みます"), '{"status":"final","answer":"調べ直した回答です。","next_step":null'),
    ], "r1-nudge", 33103)
    assert len(calls) >= 2 and env["body"] == "調べ直した回答です。"


def test_a_refusal_seen_in_the_run_counts_even_when_the_call_log_is_missing(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    real = tool_call_log.call_facts

    def facts(*a, **k):
        out = real(*a, **k)
        return out._replace(limits={**out.limits, "write_stage_refused": 0})
    monkeypatch.setattr(tool_call_log, "call_facts", facts)
    _events, env, calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-R1-9", G._final("本文です。"), no_tools=True, extra_events=[_refused(1)]),
    ], "r1-refused-seen", 33104)
    assert len(calls) == 1 and env["body"] == "本文です。"
    assert env["completion"] == "partial" and env["limits"]["write_stage_refused"] == 1


# ---- 2 巡目: 回収の経路・平文と計画書の組の状態・途中の内容の注記 ----

def test_the_partial_text_note_does_not_carry_plan_references(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _refused_once(monkeypatch)
    plan = G._PLAN_SHORT.replace("4期/02_設計/01_基本設計/税計算仕様書.md:3", "4期/03_開発/.env:3")
    _events, env, _calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-R2-1", G._inprog("まだ調べています"), plan_md=plan, no_tools=True),
    ], "r2-plan-secret", 33201, env={"style": "plan_main"})
    assert _listed(env) and ".env" not in json.dumps(env.get("notices"), ensure_ascii=False)
    assert "まだ調べています" in _notice(env, "partial_followup")


def test_the_recovery_path_also_lists_an_in_progress_answer(tmp_path, monkeypatch):
    from sherpa.providers.codex import turn_finish

    def broken_refs(*_a, **_k):
        raise RuntimeError("出典を解決できない")
    monkeypatch.setattr(turn_finish, "_resolve_answer_refs", broken_refs)
    _events, env, _calls = G._t(tmp_path, monkeypatch, [G._st("TH-R2-3", G._inprog("途中です。受付処理を読みました"))],
                                "r2-recover", 33202, env={"SHERPA_CODEX_AUTO_CONTINUE": "0"})
    assert _listed(env) and env["completion"] == "failed"
    assert "受付処理を読みました" in _notice(env, "partial_followup")


def test_a_plain_answer_is_judged_by_its_own_text_not_by_a_later_run(tmp_path, monkeypatch):
    _events, env, calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-R2-5", "税率は10%です。", no_tools=True),
        G._st("TH-R2-5", "まず資料を確認します。"),
    ], "r2-plain", 33203, env={"SHERPA_CODEX_OUTPUT_SCHEMA": "0", "SHERPA_CODEX_AUTO_CONTINUE": "0"})
    assert len(calls) == 2 and env["body"] == "税率は10%です。" and not _listed(env)


def test_a_plan_conclusion_of_only_ids_is_not_an_answer(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _refused_once(monkeypatch)
    plan = G._PLAN_SHORT.replace("短い結論です [a]。", "[a]")
    _events, env, _calls = G._t(tmp_path, monkeypatch, [G._st("TH-R2-7", plan_md=plan, no_tools=True)],
                                "r2-plan-ids", 33204, env={"style": "plan_main"})
    assert _listed(env) and env["completion"] == "failed"


# ---- 3 巡目: 回収の経路も通常の仕上げと同じ出口・計画書の結論の判定 ----

def test_a_plan_conclusion_of_only_unconfirmed_ids_is_not_an_answer(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _refused_once(monkeypatch)
    plan = G._PLAN_OPEN.replace("途中の結果です [a]。", "[a]")
    _events, env, _calls = G._t(tmp_path, monkeypatch, [G._st("TH-R3-1", plan_md=plan, no_tools=True)],
                                "r3-plan-unconfirmed", 33301, env={"style": "plan_main"})
    assert _listed(env) and env["completion"] == "failed" and "未確認:" not in env["body"]


def test_the_recovery_path_keeps_the_write_stage_note(tmp_path, monkeypatch):
    from sherpa.providers.codex import turn_finish

    def broken_refs(*_a, **_k):
        raise RuntimeError("出典を解決できない")
    monkeypatch.setattr(turn_finish, "_resolve_answer_refs", broken_refs)
    _refused_once(monkeypatch)
    _events, env, _calls = G._t(tmp_path, monkeypatch, [G._st("TH-R3-3", G._final("本文です。"))], "r3-recover-note", 33302)
    assert env["body"] == "本文です。" and env["completion"] == "partial"
    assert "write_stage" in _kinds(env) and env["limits"]["write_stage_refused"] == 1


@pytest.mark.slow
def test_the_recovery_path_without_a_body_returns_the_list_instead_of_raising(tmp_path, monkeypatch):
    from sherpa.providers.codex import turn_finish

    def broken(*_a, **_k):
        raise RuntimeError("記録をまとめられない")
    monkeypatch.setattr(turn_finish, "_record_calls_only", broken)
    _deadline_passed(monkeypatch)
    _events, env, calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-R3-5", no_tools=True, extra_events=[_read(_DOC), _cmd(1), _cmd(2)]),
        G._st("TH-R3-5", extra_events=[_cmd(3), _cmd(4)]),
    ], "r3-recover-list", 33303)
    assert len(calls) == 2 and _listed(env) and env["completion"] == "failed"


# ---- 区切り 2 の 1 巡目: 本文の選び方と打ち切りの内訳も通常の仕上げと回収の経路で共通 ----

def _break_close(monkeypatch):
    from sherpa.providers.codex import turn_finish

    def broken(*_a, **_k):
        raise RuntimeError("記録をまとめられない")
    monkeypatch.setattr(turn_finish, "_record_calls_only", broken)


def test_the_recovery_path_also_composes_the_plan_conclusion(tmp_path, monkeypatch):
    _break_close(monkeypatch)
    _deadline_passed(monkeypatch)
    _refused_once(monkeypatch)
    _events, env, _calls = G._t(tmp_path, monkeypatch, [G._st("TH-S2-1", plan_md=G._PLAN_SHORT, no_tools=True)],
                                "s2-recover-plan", 33401, env={"style": "plan_main"})
    assert env["body"].startswith("短い結論です") and not _listed(env) and env["completion"] == "partial"


def test_the_recovery_path_keeps_the_auto_continue_count(tmp_path, monkeypatch):
    _break_close(monkeypatch)
    _events, env, calls = G._t(tmp_path, monkeypatch, [
        G._st("TH-S2-2", G._inprog("まず読みます")), G._st("TH-S2-2", G._final("本文です。")),
    ], "s2-recover-limits", 33402)
    assert len(calls) == 2 and env["body"] == "本文です。" and env["limits"]["auto_continues"] == 1


def test_a_plan_conclusion_of_only_an_id_and_a_full_stop_is_not_an_answer(tmp_path, monkeypatch):
    _deadline_passed(monkeypatch)
    _refused_once(monkeypatch)
    plan = G._PLAN_SHORT.replace("短い結論です [a]。", "[a]。")
    _events, env, _calls = G._t(tmp_path, monkeypatch, [G._st("TH-S2-3", plan_md=plan, no_tools=True)],
                                "s2-plan-stop", 33403, env={"style": "plan_main"})
    assert _listed(env) and env["completion"] == "failed"


def test_an_empty_final_uses_the_plan_conclusion(tmp_path, monkeypatch):
    _events, env, _calls = G._t(tmp_path, monkeypatch, [G._st("TH-S2-4", G._final(""), plan_md=G._PLAN_SHORT)],
                                "s2-empty-plan", 33404, env={"style": "plan_main"})
    assert env["body"].startswith("短い結論です") and not _listed(env) and TC.NO_ANSWER_TEXT not in env["headline"]


# ---- 区切り 2 の 2 巡目: 手順の中で例外を握り、通常の仕上げと同じ手順を通る ----

def _sources(env) -> list:
    return sorted(s.get("doc_id") or s.get("path") or json.dumps(s, ensure_ascii=False, sort_keys=True)
                  for s in env.get("sources") or [])


def test_a_failure_while_closing_still_verifies_the_sources_like_the_normal_finish(tmp_path, monkeypatch):
    plan = G._PLAN_SHORT.replace("4期/02_設計/01_基本設計/税計算仕様書.md:3", "4期/03_開発/.env:3")
    steps = [G._st("TH-S22-1", plan_md=plan, no_tools=True)]
    (tmp_path / "normal").mkdir()
    (tmp_path / "broken").mkdir()
    with monkeypatch.context() as m:
        _deadline_passed(m)
        _refused_once(m)
        _e, normal, _c = G._t(tmp_path / "normal", m, steps, "s22-normal", 33501, env={"style": "plan_main"})
    _break_close(monkeypatch)
    _deadline_passed(monkeypatch)
    _refused_once(monkeypatch)
    _e, broken, _c = G._t(tmp_path / "broken", monkeypatch, steps, "s22-broken", 33502, env={"style": "plan_main"})
    assert broken["body"] == normal["body"] and _sources(broken) == _sources(normal)
    assert broken.get("codex_referenced_docs") == normal.get("codex_referenced_docs")


@pytest.mark.parametrize("step", ["_record_calls_only", "_resolve_answer_refs"])
def test_a_failure_while_finishing_still_marks_an_unfinished_turn(tmp_path, monkeypatch, step):
    from sherpa.providers.codex import turn_finish

    def broken(*_a, **_k):
        raise RuntimeError("仕上げの一部が失敗した")
    monkeypatch.setattr(turn_finish, step, broken)
    _events, env, _calls = G._t(tmp_path, monkeypatch, [G._st("TH-S22-2", "まず資料を確認します。")], f"s22-{step}", 33503,
                                env={"SHERPA_CODEX_AUTO_CONTINUE": "0", "SHERPA_CODEX_OUTPUT_SCHEMA": "0"})
    assert env.get("codex_stopped_early") is True and "stopped_early" in _kinds(env)


# ---- 区切り 2 の 3 巡目: あとから形を付ける構成の控えも、状態は 1 つ ----

def test_late_schema_keeps_a_cut_final_after_the_nudge_over_the_rejected_answer(tmp_path, monkeypatch):
    from sherpa.providers.codex import turn_loop
    # この偽の codex は道具の使い方を記録しないので、道具ゼロの促しは最初の 1 回を出す
    monkeypatch.setattr(turn_loop, "_tool_zero_due",
                        lambda _ctx, st, _decision: not st._tool_zero_nudged and st.attempt_returncode == 0)
    cut = '{"status":"final","answer":"調べ直した回答です。","next_step":null'
    env, calls = L._go(tmp_path, monkeypatch, [
        L._investigate("TH-S23-1", "調べる前の回答です。"),
        L._shape("TH-S23-1", L._shape_json("final", "調べる前の結論です。")),
        L._investigate("TH-S23-1", cut, tool_ids=["t1"]),
        L._shape("TH-S23-1", '{"status":'),
    ], "s23-late-nudge")
    assert len(calls) == 4 and env["body"] == "調べ直した回答です。"
    assert "ledger_unfinished" not in _kinds(env) and "truncated" in _kinds(env)


# ---- A10: 一覧へ差し替える本文と、仕上げの途中の停止 ----

def test_a_listed_in_progress_answer_keeps_no_sources_claims_or_checks_of_the_replaced_text(tmp_path, monkeypatch):
    """一覧へ差し替えた本文に、差し替える前の本文から作った出典・主張・照らし合わせを残さない。"""
    claim = {"id": "c1", "status": "confirmed", "text": "受付処理がある", "evidence_refs": [f"{_DOC}:1"],
             "reason": "", "reason_code": "", "evidence_kinds": ["source"], "item_ids": []}
    row = {"item": "税率", "spec_text": "10%", "spec_ref": f"{_DOC}:1", "source_text": "0.1",
           "source_ref": f"{_DOC}:1", "verdict": "match"}
    msg = json.dumps({"status": "in_progress", "answer": f"途中です。\n\n参照した資料:\n- {_DOC}", "next_step": "続けます",
                      "claims": [claim], "reconciliation": [row]}, ensure_ascii=False)
    _events, env, _calls = G._t(tmp_path, monkeypatch, [G._st("TH-A10-1", msg, extra_events=[_read(_DOC)])],
                                "a10-listed", 33601, env={"SHERPA_CODEX_AUTO_CONTINUE": "0"})
    assert _listed(env) and env["completion"] == "failed"
    data = env.get("data") or {}
    assert not ({"claims", "claims_invalid", "evidence_gate", "reconciliation"} & set(data))
    assert not ({"citations", "codex_referenced_docs", "sources_verified"} & set(env))


def test_a_stop_while_finishing_is_not_listed(tmp_path, monkeypatch):
    """仕上げの途中で利用者が止めたターンは一覧にせず、止めた回答として返す。"""
    from sherpa.providers.codex import turn_finish
    stop = threading.Event()
    real_ctx, real_impact = G.helper._ctx, turn_finish.build_impact_list

    def ctx_with_stop(*a, **k):
        ctx = real_ctx(*a, **k)
        ctx.stop_event = stop
        return ctx

    def impact_then_stop(*a, **k):
        stop.set()
        return real_impact(*a, **k)
    monkeypatch.setattr(G.helper, "_ctx", ctx_with_stop)
    monkeypatch.setattr(turn_finish, "build_impact_list", impact_then_stop)
    _events, env, _calls = G._t(tmp_path, monkeypatch, [G._st("TH-A10-2", G._inprog("途中です。受付処理を読みました"))],
                                "a10-stop", 33602, env={"SHERPA_CODEX_AUTO_CONTINUE": "0"})
    assert stop.is_set() and not _listed(env) and "partial_followup" not in _kinds(env)
    assert env["completion"] == "stopped" and "stopped" in _kinds(env) and "受付処理を読みました" in env["body"]


def test_a_stop_while_finishing_still_takes_the_reference_block_out_of_the_answer(tmp_path, monkeypatch):
    """出典を作る前は一覧に見えたターンが仕上げの途中の停止で一覧にならなかったときも、確かめていない参照の欄を本文に残さない。"""
    from sherpa.providers.codex import turn_finish
    stop = threading.Event()
    real_ctx, real_impact = G.helper._ctx, turn_finish.build_impact_list

    def ctx_with_stop(*a, **k):
        ctx = real_ctx(*a, **k)
        ctx.stop_event = stop
        return ctx

    def impact_then_stop(*a, **k):
        stop.set()
        return real_impact(*a, **k)
    monkeypatch.setattr(G.helper, "_ctx", ctx_with_stop)
    monkeypatch.setattr(turn_finish, "build_impact_list", impact_then_stop)
    answer = f"途中です。受付処理を読みました\n\n参照した資料:\n- {_DOC}"
    _events, env, _calls = G._t(tmp_path, monkeypatch, [G._st("TH-A10-3", G._inprog(answer), extra_events=[_read(_DOC)])],
                                "a10-stop-refs", 33603, env={"SHERPA_CODEX_AUTO_CONTINUE": "0"})
    assert env["completion"] == "stopped" and "受付処理を読みました" in env["body"]
    assert "参照した資料" not in env["body"] and "codex_referenced_docs" in env
