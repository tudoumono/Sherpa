"""回答の実行の流れ（`CodexProvider.run` の入口から `prepare_run`・`_attempt`・`_continue_until_done`・`close_session`・`assemble_result`）の出力の固定のケース。

1 ケースは 1 つ以上のターン（同じ置き場・同じ会話）。土台は `_function_golden_codex_turn.py`、偽の codex に流す行の部品は `_function_golden_codex_steps.py`、
台帳・続き・作成のケースは `_function_golden_codex_cases_b.py`。
"""
from __future__ import annotations

import importlib
import logging
import os
from pathlib import Path

from _function_golden_codex_cases_b import CASES_B, SLOW_B
from _function_golden_codex_steps import (ANSWER, CID, DOC_SPEC, DOC_TAX, GOOD, JCL, SRC_BILL, SRC_TAX, case, cmd,
                                          final, item, mcp, msg, one, step, thread, turn, usage)


def targets():
    names = ("provider", "turn_prepare", "codex_attempt", "turn_loop", "turn_finish")
    return [importlib.import_module(f"sherpa.providers.codex.{n}") for n in names]


_GRAPH_IMPACT = {"count": 2, "impact": [{"path": SRC_TAX, "canonical_id": "TAXCALC"},
                                        {"path": JCL, "canonical_id": "NIGHTLY"}],
                 "coverage": {"complete": False, "limits": [{"kind": "depth"}]}}
_GRAPH_RESOLVE = {"count": 1, "candidates": [{"path": SRC_BILL, "canonical_id": "BILLGEN"}]}
_NEIGHBORS = {"neighbors": [{"name": "TAXCALC", "path": SRC_TAX, "rel": "CALLS"},
                            {"name": "BILLGEN", "path": SRC_BILL, "rel": "CALLS"}]}
_ERA = {"error": "graph_reingest_required", "stored_era": "old-era"}
_ASK = {"prompt": "どちらの締めを調べますか", "mode": "single",
        "options": [{"id": "m", "label": "月次"}, {"id": "d", "label": "日次", "description": "毎日の締め"}]}

_PROGRESS = "まず資料を確認します。"
_PROGRESS2 = "次に影響範囲を確認します。"
_IO_CALLS = {"n": 0}


def _io_guard():
    """起動の直前の確かめ（2 回目から）で止まる、送信の許可の確かめの代わり。"""
    _IO_CALLS["n"] += 1
    if _IO_CALLS["n"] > 1:
        raise importlib.import_module("sherpa.llm").PreflightRejected("偽: 送信の許可が無い")



def _reset_io_guard(users):
    _IO_CALLS["n"] = 0


_SANDBOX = "sherpa.providers.codex.sandbox"
_HELD: dict = {}


def _real_codex_home(users):
    """利用者の実の CODEX_HOME に認証のファイルを置く。"""
    home = users.parent / "real-codex-home"
    home.mkdir()
    (home / "auth.json").write_text("{}", encoding="utf-8")


class _AuthLinkLogged:
    """`codex_cli` が引く `sandbox` の代わり。設定を書く本物を呼んだ後、ターン用の CODEX_HOME の認証のファイルの指す先をログに残す（ほかは本物）。"""

    def __getattr__(self, name):
        return getattr(importlib.import_module(_SANDBOX), name)

    def _write_codex_authoring_config(self, codex_home, *a, **kw):
        importlib.import_module(_SANDBOX)._write_codex_authoring_config(codex_home, *a, **kw)
        auth = Path(codex_home) / "auth.json"
        logging.getLogger("sherpa.golden").info(
            "auth.json -> %s", os.readlink(auth) if auth.is_symlink() else "（なし）")


def _venv_symlink(users):
    """解釈系の置き場を symlink にする（直読を許さないターンの deny から落ちる）。"""
    real = users.parent / "venv-real"
    real.mkdir()
    _HELD["venv"] = users.parent / "venv-link"
    _HELD["venv"].symlink_to(real)


def _provider(**fixed):
    """`agents.CodexProvider` の代わり（本物に `fixed` の引数を足して作る）。"""
    def make(*a, **kw):
        return importlib.import_module("sherpa.providers.codex.provider").CodexProvider(*a, **kw, **fixed)
    return make


CASES_A = {
    # ── 入口と _attempt: 偽の codex に流す行の表 ──
    "plain_text_answer": one(cmd("rg 締め"), msg(GOOD), usage(), schema=0, step_kw={"o": "最終メッセージの別の本文"}),
    "structured_answer_with_refs": one(thread("th-e"), cmd("rg 締め"), mcp("read_doc", {"doc_id": DOC_SPEC}), msg(final(GOOD)),
                                       usage()),
    "schema_v1_answer": one(cmd("rg 締め"), msg('{"status": "final", "answer": "' + ANSWER + '", "next_step": null}'),
                            usage(), schema=1, env={"SHERPA_CODEX_WALL_CLOCK_LIMIT_S": "0"}),
    "broken_lines_then_answer": one(
        "", "not json at all", "[1, 2, 3]", {"type": 5, "note": "型が文字列でない"}, '"just a string"', {"type": "item.completed", "item": None},
        {"type": "item.completed", "item": "x"}, {"type": "item.completed", "item": {"id": "z"}},
        {"type": "item.started", "item": {"id": "z2", "type": "  "}}, {"type": "session.note"},
        cmd("rg 締め"), msg(final(GOOD)), usage()),
    "stream_error_plain_prefers_last_message": one(
        {"__bytes__": "fffe41"}, cmd("rg 締め"), msg("途中の本文です。"), step_kw={"o": GOOD, "hang": 30}, schema=0),
    "only_broken_lines": one("{broken", {"type": "item.completed", "item": None}),
    "invalid_utf8_stream_prefers_last_message": one(
        {"__bytes__": "fffe41"}, cmd("rg 締め"), msg(final("途中の本文です。")), step_kw={"o": final(GOOD), "hang": 30}),
    "turn_failed_info_in_error": one(
        cmd("rg 締め"), {"type": "turn.failed", "error": {"codex_error_info": "context_window_exceeded",
                                                         "code": "other"}}),
    "error_info_top_level": one(cmd("rg 締め"), {"type": "error", "codex_error_info": "usage_limit_exceeded"}),
    "turn_failed_code_only_with_answer": one(
        cmd("rg 締め"), msg(final(GOOD)), {"type": "turn.failed", "error": {"code": "rate_limited"}},
        {"type": "turn.failed", "error": {"code": "second_is_ignored"}}),
    "turn_failed_message_classified": one(
        cmd("rg 締め"), {"type": "turn.failed", "error": {"message": "The model ran out of room in its window"}}),
    "turn_failed_unclassified": one(cmd("rg 締め"), {"type": "error", "message": "何かが起きた"}, step_kw={"exit": 1}),
    "tool_kinds_each": one(
        cmd("bash -lc \"grep -n 締め src\"", id="c1", status="in_progress", exit_code=None, etype="item.started"),
        cmd("bash -lc \"grep -n 締め src\"", id="c1", exit_code=None),
        cmd("bash -lc 'sed -n 1,20p a.cbl'", id="c2", exit_code=1),
        cmd("find . -name '*.md'", id="c3"), cmd("python3 x.py", id="c4", status="failed", exit_code=2),
        mcp("read_around", {"doc_id": DOC_SPEC, "line": 3}, id="t1"),
        mcp("xlsx_sheets", {"doc_id": "4期/02_設計/一覧.xlsx"}, id="t2"), mcp("xlsx_sheets", {"doc_id": 7}, id="t2b"),
        mcp("compare_documents", {"left_doc_id": DOC_SPEC, "right_doc_id": DOC_TAX}, id="t3",
            result={"status": "comparable"}),
        mcp("compare_documents", {"left_doc_id": SRC_BILL, "right_doc_id": SRC_TAX}, id="t4",
            result={"status": "not_comparable"}),
        mcp("list_docs", {"query": "請求"}, id="t5"), mcp("glob_search", {"name_pattern": "*.cbl"}, id="t6"),
        mcp("folder_tree", {"path_prefix": "4期/03_開発"}, id="t7"), mcp("es_search", {"query": "締め"}, id="t8"),
        mcp("ripgrep_search", {"pattern": "CLOSE"}, id="t9"), mcp("unknown_tool", {"id": "x1"}, id="t10"),
        mcp("read_doc", {"doc_id": DOC_TAX}, id="t11", status="failed"),
        mcp("read_doc", {"doc_id": SRC_TAX}, id="t12", result={"error": "x"}, is_error=True),
        mcp("read_doc", {"doc_id": JCL}, id="t13", error={"message": "x"}),
        mcp("read_doc", "引数が文字列", id="t14"), mcp("read_doc", {"doc_id": 42}, id="t15"),
        mcp("ledger_manifest_set", {"question_kind": "list", "items": ["a", "b"]}, id="t16"),
        mcp("ledger_item_put", {"id": "a", "status": "source_confirmed"}, id="t17"),
        mcp("ledger_item_put", {"id": "b", "status": ["x"]}, id="t18"),
        mcp("ledger_status", {}, id="t19"), mcp("ledger_review_put", {"verdict": "mostly_answered"}, id="t20"),
        item("item.completed", id="w1", type="web_search", query="締め"), item("item.completed", id="f1", type="file_change"),
        msg(final(GOOD)), usage()),
    "graph_tools": one(
        mcp("graph_neighbors", {"name": "BILLGEN"}, id="g1", result=_NEIGHBORS),
        mcp("graph_resolve", {"name": "BILLGEN"}, id="g2", result=_GRAPH_RESOLVE),
        mcp("graph_impact", {"canonical_id": "BILLGEN"}, id="g3", result=_GRAPH_IMPACT),
        mcp("graph_impact", {"canonical_id": "NOPE"}, id="g4", result={"error": "graph_start_not_found"}),
        mcp("graph_resolve", {"name": "X"}, id="g5", result={"error_code": "graph_unavailable"}),
        mcp("graph_impact", {"canonical_id": "Y"}, id="g6", status="in_progress", etype="item.started"),
        mcp("graph_resolve", {"name": "Z"}, id="g7", result="壊れた結果"),
        msg(final(GOOD)), usage(), lens="impact", message="BILLGEN を変えたときの影響先を一覧で"),
    "graph_neighbors_troubleshoot": one(
        mcp("graph_neighbors", {"name": "BILLGEN"}, id="g1", result=_NEIGHBORS), msg(final(GOOD)), usage(),
        lens="troubleshoot", message="夜間の締めが止まった原因を探して"),
    "graph_schema_era_mismatch": one(
        mcp("graph_neighbors", {"name": "BILLGEN"}, id="g1", result=_ERA, is_error=True),
        mcp("graph_impact", {"canonical_id": "BILLGEN"}, id="g2", result=_ERA, is_error=True),
        cmd("rg BILLGEN"), msg(final(GOOD)), usage(), lens="impact"),
    "mcp_resent_and_in_flight": one(
        mcp("read_doc", {"doc_id": DOC_SPEC}, id="t1", status="in_progress", etype="item.started"),
        mcp("read_doc", {"doc_id": DOC_TAX}, id="t2", status="in_progress", etype="item.started"),
        mcp("read_doc", {"doc_id": DOC_SPEC}, id="t1", status="in_progress", etype="item.updated"),
        mcp("read_doc", {"doc_id": DOC_SPEC}, id="t1"), mcp("read_doc", {"doc_id": DOC_SPEC}, id="t1"),
        mcp("read_doc", {"doc_id": DOC_TAX}, id="t2", status="failed", etype="item.updated"),
        mcp("read_doc", {"doc_id": DOC_TAX}, id="t2"), msg(final(GOOD)), usage()),
    "items_without_id": one(
        mcp("read_doc", {"doc_id": DOC_SPEC}, id=None, status="in_progress", etype="item.started"),
        mcp("read_doc", {"doc_id": DOC_SPEC}, id=None), mcp("read_doc", {"doc_id": DOC_SPEC}, id=None),
        {"type": "item.completed", "item": {"type": "command_execution", "command": "ls", "status": "completed"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": final(GOOD)}}, usage()),
    "ask_user_captured": one(
        cmd("rg 締め"), mcp("ask_user", _ASK, id="q1", status="in_progress", etype="item.started"),
        msg(final("確認の後の本文")), usage(), step_kw={"hang": 30}),
    "ask_user_without_prompt_completed": one(
        mcp("ask_user", {"options": "壊れた選択肢"}, id="q1"), msg(final(GOOD)), usage(), step_kw={"hang": 30}),
    "ask_user_disabled_by_confirm_id": one(
        mcp("ask_user", _ASK, id="q1", status="in_progress", etype="item.started"),
        mcp("ask_user", _ASK, id="q1"), cmd("rg 締め"), msg(final(GOOD)), usage(),
        message="確認ID: q-1 月次の締めについて"),
    "ask_user_from_child_sidecar": one(
        cmd("rg 締め"), msg(final(GOOD)), usage(),
        step_kw={"facts": [{"tool": "ask_user", "facts": {"ask": {"type": "question", "prompt": "子からの確認",
                                                                   "options": []}}}]}),
    "spawn_agent_reasoning_and_messages": one(
        item("item.completed", id="s1", type="collab_tool_call", tool="spawn_agent",
             receiver_thread_ids=["child-1", "", 3]),
        item("item.started", id="s2", type="collab_tool_call", tool="spawn_agent", receiver_thread_ids=["child-x"]),
        item("item.completed", id="r1", type="reasoning", text="<|thinking|>まず資料を見る\n\n  次に<b>ソース</b>を確かめる  "),
        item("item.completed", id="r2", type="reasoning", text=""), item("item.updated", id="r3", type="reasoning", text="途中"),
        cmd("rg 締め"), msg("回答の途", id="m1", etype="item.updated"), msg(final("回答の途中"), id="m1", etype="item.updated"),
        msg(12345, id="m2"), msg("", id="m3"), msg(final(GOOD), id="m1"), msg("{壊れた JSON", id="m4", etype="item.updated"),
        usage()),
    "partial_message_only": one(cmd("rg 締め"), msg(final(GOOD), etype="item.updated"), usage()),
    "close_while_streaming": one(cmd("rg 締め", id="c1"), cmd("rg 請求", id="c2"), msg(final(GOOD)), usage(),
                                 close_after=7, step_kw={"hang": 30}),
    "codex_cannot_start": one(msg(final(GOOD)), broken_codex=True),
    "wait_times_out": one(msg(final(GOOD)), usage(), wait_timeout=True, step_kw={"close_stdout": True, "hang": 30}),
    "startup_failure_with_stderr": one(step_kw={"exit": 2, "stderr": "codex: 認証が見つかりません\n" * 3}),
    "no_output_exit_zero": one(),
    "stop_while_running": one(cmd("rg 締め"), msg(final("途中まで")), step_kw={"hang": 30}, stop_after=7),
    "non_dict_line_only_broken": one("[1, 2, 3]", msg(final(GOOD)), usage()),
    "typeless_item_only_broken": one({"type": "item.completed", "item": {"id": "z"}}, msg(final(GOOD)), usage()),
    "non_text_message_only_broken": one(msg(12345, id="m0"), msg(final(GOOD)), usage()),
    "thread_id_empty_last": one(thread("th-e1"), thread(""), cmd("rg 締め"), msg(final(GOOD)), usage(), conversation_id=CID),
    "thread_then_items_without_id": one(
        thread("th-ni"), mcp("read_doc", {"doc_id": DOC_SPEC}, id=None),
        {"type": "item.completed", "item": {"type": "command_execution", "command": "ls", "status": "completed"}},
        msg(final(GOOD)), usage()),
    "turn_failed_code_top_level": one(cmd("rg 締め"), {"type": "turn.failed", "code": "server_overloaded"}),
    "turn_completed_without_usage": one(cmd("rg 締め"), usage(), msg(final(GOOD)), {"type": "turn.completed"}),
    "openai_io_blocked_at_launch": one(msg(final(GOOD)), consts=[("sherpa.llm", "assert_openai_io_allowed", _io_guard)],
                                       before=_reset_io_guard),
    "continue_attempt_startup_failure": case(turn(
        step(thread("th-sf"), cmd("ls"), msg(_PROGRESS)), step(exit=2, stderr="codex: 起動に失敗しました\n" * 2),
        conversation_id=CID), schema=0),
    "continue_after_turn_failed": case(turn(
        step(thread("th-tf2"), cmd("ls"), msg(_PROGRESS), {"type": "turn.failed", "error": {"code": "boom"}}),
        step(thread("th-tf2"), cmd("rg 締め"), msg(GOOD)), conversation_id=CID), schema=0),
    "last_message_unlocked_later": case(turn(
        step(thread("th-ul"), cmd("ls"), msg(_PROGRESS), o=_PROGRESS2, ro_tmp=True),
        step(thread("th-ul"), cmd("rg 締め"), msg(_PROGRESS), rw_tmp=True),
        step(thread("th-ul"), cmd("rg 請求"), o=_PROGRESS2), conversation_id=CID), schema=0),
    "wall_clock_across_attempts": case(turn(
        step(thread("th-wa"), cmd("ls"), msg(_PROGRESS), hang=1.5), step(thread("th-wa"), cmd("rg 締め"), msg(GOOD), hang=3),
        conversation_id=CID), schema=0, env={"SHERPA_CODEX_WALL_CLOCK_LIMIT_S": "4"}),
    "ask_user_long_prompt_with_calls": one(
        thread("th-aq"), mcp("ask_user", {**_ASK, "prompt": "締めの対象を選んでください。" * 6}, id="q1", status="in_progress",
                             etype="item.started"), usage(), conversation_id=CID,
        step_kw={"hang": 30, "calls": [{"tool": "ask_user", "status": "ok", "count": 0, "ms": 1, "args": {}}]}),
    "spawn_agent_only_answer": one(
        thread("th-sp"), item("item.completed", id="s1", type="collab_tool_call", tool="spawn_agent",
                              receiver_thread_ids=["child-2"]),
        msg(final(GOOD)), usage(), conversation_id=CID),
    "graph_resolve_long_summary": one(
        mcp("graph_resolve", {"name": "BILLGEN"}, id="g1", result={"count": 3, "candidates": [
            {"path": f"4期/03_開発/01_ソース/とても長いフォルダの名前_{i}/さらに長いサブフォルダの名前/BILLGEN{i}.cbl",
             "canonical_id": f"BILLGEN{i}"} for i in range(3)]}),
        msg(final(GOOD)), usage(), lens="impact"),
    "mcp_in_flight_across_attempts": case(turn(
        step(thread("th-mf"), mcp("read_doc", {"doc_id": DOC_SPEC}, id="t1", status="in_progress", etype="item.started"),
             mcp("read_doc", {"doc_id": DOC_TAX}, id="t2", status="in_progress", etype="item.started"),
             mcp("read_doc", {"doc_id": DOC_SPEC}, id="t1"), mcp("read_doc", {"doc_id": DOC_TAX}, id="t2"), msg(_PROGRESS)),
        step(thread("th-mf"), mcp("read_doc", {"doc_id": DOC_SPEC}, id="t1", status="in_progress", etype="item.started"),
             mcp("read_doc", {"doc_id": DOC_SPEC}, id="t1"), msg(GOOD)), conversation_id=CID), schema=0),
    "empty_completed_message_last": one(cmd("rg 締め"), msg(_PROGRESS), msg(GOOD, id="m2"), msg("", id="m3"), usage(),
                                        schema=0, conversation_id=CID),
    "thread_ids_and_usage": one(
        thread("th-a"), thread(""), thread("th-b"), cmd("rg 締め"), usage(100, 10, 10, 1), msg(final(GOOD)), usage(150, 20, 30, 5),
        conversation_id=CID),
    # ── 起動の設定（build_launch・_write_codex_authoring_config）──
    "auth_linked_from_real_codex_home": one(
        cmd("rg 締め"), msg(final(GOOD)), usage(), env={"CODEX_HOME": "{tmp}/real-codex-home"}, before=_real_codex_home,
        consts=[("sherpa.providers.codex.codex_cli", "sandbox", _AuthLinkLogged())]),
    "codex_link_dirs_read": one(cmd("rg 締め"), msg(final(GOOD)), usage(), consts=[
        (_SANDBOX, "_codex_link_dirs", lambda: [Path("/golden/link-a"), Path("/golden/link b")])]),
    "direct_read_failed_venv_symlink": one(
        cmd("rg 締め"), msg(final(GOOD)), usage(), before=_venv_symlink, consts=[(_SANDBOX, "_venv_root", lambda: _HELD["venv"])],
        kwdefaults=[(_SANDBOX, "_enumerate_sensitive", {"max_hits": 200, "max_files": 1})]),
    "openai_api_key_given": one(cmd("rg 締め"), msg(final(GOOD)), usage(),
                                consts=[("sherpa.agents", "CodexProvider", _provider(openai_api_key="golden-not-a-key"))]),
    "web_search_allowed_without_sandbox": one(
        cmd("rg 締め"), msg(final(GOOD)), usage(), sandbox="0", settings={"web_search_allowed": True},
        consts=[("sherpa.agents", "CodexProvider", _provider(web_search=True))]),
    # Codex(Ollama): 道具の名前の一文（プロンプト）・作業フォルダの中の計画書の場所（AGENTS.md）・接続先の設定（config.toml）
    "ollama_tool_name_and_plan_path": one(
        mcp("list_docs", {"query": "締め"}), msg(final(GOOD)), usage(),
        consts=[("sherpa.agents", "CodexProvider", _provider(ollama_base_url="http://127.0.0.1:11434"))], style="plan_main"),
}

CASES = {**CASES_A, **CASES_B}

SLOW: set = {*SLOW_B, "wall_clock_across_attempts"}
