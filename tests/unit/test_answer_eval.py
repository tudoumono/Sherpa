"""質問から回答までの測定（scripts/bench/answer_eval.py・answer_eval_metrics.py）の集計の計算を固定する（DB・docker・モデルなし）。"""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from sherpa import model_catalog

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"bench_{name}", ROOT / "scripts" / "bench" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


ae = _load("answer_eval")
aem = ae.aem
T0 = 1_700_000_000.0


def _thread(events, subagent=False, parent_tid=None):
    return aem.ct.Thread(path=Path("x.jsonl"), tid="t", parent_tid=parent_tid, subagent=subagent, events=events)


def _item(ep, ptype, **payload):
    kind = "event_msg" if ptype in ("task_started", "agent_message", "mcp_tool_call_end", "token_count") else "response_item"
    return (ep, {"type": kind, "payload": {"type": ptype, **payload}})


def test_gold_counts_each_document_once_and_matches_derived_names():
    gold = ["会員窓口/01_業務/解約受付手順書.docx", "会員窓口/03_ソース/KMB0420.cbl", "会員窓口/03_ソース/KMB0420.cbl"]
    names = ["会員窓口/01_業務/解約受付手順書.docx.md:12", "別の資料.xlsx"]
    got = aem.cited_gold(names, gold)
    assert got["n"] == 2 and got["cited"] == 1 and got["hit"] is True and got["recall"] == 0.5
    assert aem.cited_gold([], gold)["hit"] is False
    assert not aem.doc_matches("会員窓口/01_業務/解約受付手順書.docx.bak", gold[0])


def test_first_evidence_takes_earliest_output_with_gold_even_json_escaped():
    gold = ["在庫管理/在庫引当設計書.docx"]
    escaped = json.dumps({"hits": [{"doc": gold[0]}]})          # 日本語が \\u の形で入った MCP の結果
    th = _thread([
        _item(T0 + 1, "function_call", name="exec_command", call_id="a", arguments='{"cmd": "rg 在庫引当設計書"}'),
        _item(T0 + 2, "function_call_output", call_id="a", output="no match"),
        _item(T0 + 9, "function_call_output", call_id="b", output="在庫管理/在庫引当設計書.docx.md:3: ..."),
        _item(T0 + 5, "mcp_tool_call_end", call_id="c", result={"Ok": {"content": [{"text": escaped}]}}),
    ])
    assert aem.first_evidence([th], aem.needles(gold)) == T0 + 5
    assert aem.since(T0, aem.first_evidence([th], aem.needles(["無い資料.pdf"]))) is None


def test_first_evidence_skips_listing_outputs():
    gold = ["会員窓口/01_業務/解約受付手順書.docx"]
    th = _thread([
        _item(T0 + 1, "function_call", name="list_docs", call_id="a", arguments="{}"),
        _item(T0 + 2, "function_call_output", call_id="a", output=gold[0]),
        _item(T0 + 3, "function_call", name="exec_command", call_id="b", arguments='{"cmd": "cd kb && find . -name x"}'),
        _item(T0 + 4, "function_call_output", call_id="b", output=gold[0]),
        _item(T0 + 5, "function_call", name="exec_command", call_id="c", arguments='{"cmd": "find . | xargs rg 解約"}'),
        _item(T0 + 6, "function_call_output", call_id="c", output=gold[0] + ":3: 解約"),
    ])
    assert aem.first_evidence([th], aem.needles(gold)) == T0 + 6


def test_rollout_marks_ignore_subagent_start_and_text():
    parent = _thread([_item(T0 + 3, "task_started"), _item(T0 + 8, "agent_message", message="x")])
    child = _thread([_item(T0 + 1, "task_started"), _item(T0 + 2, "agent_message", message="y"),
                     _item(T0 + 4, "function_call", name="mcp__sherpa__es_search", call_id="c")], subagent=True)
    marks = aem.rollout_marks([parent, child])
    assert marks == {"task_started": T0 + 3, "first_call": T0 + 4, "first_agent_message": T0 + 8}


def test_model_wait_counts_gaps_to_calls_and_final_message_once():
    th = _thread([_item(T0, "task_started"),
                  _item(T0 + 10, "function_call", name="es_search", call_id="a"),
                  _item(T0 + 10, "function_call", name="read_doc", call_id="b"),
                  _item(T0 + 12, "function_call_output", call_id="a"),
                  _item(T0 + 13, "function_call_output", call_id="b"),
                  _item(T0 + 20, "message", role="user"),
                  _item(T0 + 33, "message", role="assistant")])
    child = _thread([_item(T0, "task_started"), _item(T0 + 50, "function_call", name="x", call_id="c")], subagent=True)
    assert aem.model_wait([th, child]) == 30000


def test_programs_split_pipelines_and_unwrap_shell():
    assert aem.programs("cd /x && rg -n 'a|b' . | head -20; cat f") == ["cd", "rg", "head", "cat"]
    assert aem.programs("bash -lc \"FOO=1 python3 -c 'x' | wc -l\"") == ["python3", "wc"]
    assert aem.programs("./資料を開く.sh") == [aem.OTHER_PROGRAM]
    assert aem.programs(None) == []


def test_call_stats_separates_shell_from_tools():
    calls = [aem.ct.Call(ts=1, thread=None, call_id="1", name="exec_command", command="rg x | head", duration_ms=300,
                         result_bytes=900),
             aem.ct.Call(ts=2, thread=None, call_id="2", name="exec_command", command="sed -n 1,5p f", duration_ms=100,
                         result_bytes=50),
             aem.ct.Call(ts=3, thread=None, call_id="3", name="es_search", duration_ms=2000),
             aem.ct.Call(ts=4, thread=None, call_id="4", name="es_search", duration_ms=500)]
    tools, shell = aem.call_stats(calls)
    assert tools == {"es_search": {"calls": 2, "ms_sum": 2500, "ms_max": 2000}}
    assert shell == {"calls": 2, "ms_sum": 400, "ms_max": 300, "bytes_sum": 950, "bytes_max": 900,
                     "programs": {"rg": 1, "head": 1, "sed": 1}}


def test_tool_log_counts_repeats_errors_and_only_this_conversation():
    log = "\n".join([
        '2026-12-15 10:00:00 INFO sherpa.codex: tool_call conv=7 turn=u attempt=1 call=a role=parent tool=es_search '
        'status=ok count=3 ms=120 query="請求 締め" doc=会員窓口/a.docx',
        '2026-12-15 10:00:01 INFO sherpa.codex: tool_call conv=7 turn=u attempt=1 call=b role=parent tool=es_search '
        'status=ok count=3 ms=80 repeat=2 query="請求 締め"',
        '2026-12-15 10:00:02 INFO sherpa.codex: tool_call conv=7 turn=u attempt=1 call=c role=child tool=ripgrep_search '
        'status=error count=0 ms=110000 error=tool_deadline_exceeded query="ms=99999 repeat=9"',
        '2026-12-15 10:00:03 INFO sherpa.codex: tool_call conv=7 turn=u attempt=1 call=d role=parent tool=ripgrep_search '
        'status=error count=0 ms=0 error=tool_busy',
        '2026-12-15 10:00:04 INFO sherpa.codex: tool_call conv=70 turn=v attempt=1 call=e role=parent tool=es_search '
        'status=ok count=1 ms=5',
    ])
    got = aem.parse_tool_log(log, 7)
    assert got["rows"] == 4 and got["repeats"] == 1 and got["deadline"] == 1 and got["busy"] == 1
    assert got["by_tool"]["es_search"] == {"calls": 2, "ms_sum": 200, "ms_max": 120, "repeats": 1, "errors": {},
                                           "roles": {"parent": 2}}
    assert got["by_tool"]["ripgrep_search"]["ms_max"] == 110000


def test_window_and_breakdown_and_since():
    rows = [{"t0": T0 + 1, "t1": T0 + 1.5}, {"t0": T0 + 2, "t1": T0 + 4}, {"t0": T0 - 5, "t1": T0 - 4}, {"t0": T0 + 99}]
    assert aem.window_stats(rows, T0, T0 + 10) == {"calls": 2, "ms_sum": 2500, "ms_max": 2000}
    assert aem.breakdown(0, [], [], []) is None
    assert aem.since(T0, T0 + 12.345) == 12.3


def test_summarize_groups_by_scope_and_depth_with_median_and_max():
    def turn(scope, depth, final, hit, status="answer", evidence=None):
        return {"scope": scope, "depth": depth, "status": status, "times": {"final": final, "first_evidence": evidence},
                "gold": {"hit": hit, "recall": 1.0 if hit else 0.0}}
    turns = [turn("wide", "quick", 10.0, True, evidence=4.0), turn("wide", "quick", 30.0, False),
             turn("wide", "quick", 20.0, True, evidence=8.0), turn("narrow", "deep", None, False, status="timeout")]
    groups = {(g["scope"], g["depth"]): g for g in aem.summarize(turns)}
    q = groups[("wide", "quick")]
    assert (q["turns"], q["answered"], q["hit"], q["evidence"]) == (3, 3, 2, 2)
    assert q["final_s"] == {"n": 3, "median": 20.0, "max": 30.0}
    assert q["first_evidence_s"] == {"n": 2, "median": 6.0, "max": 8.0}
    d = groups[("narrow", "deep")]
    assert d["answered"] == 0 and d["final_s"]["median"] is None


def test_narrow_scope_and_plan_order():
    assert ae.narrow_scope(["在庫管理/02_設計/01_基本設計/a.docx", "在庫管理/02_設計/01_基本設計/b.xlsx"]) == "在庫管理/02_設計/01_基本設計"
    assert ae.narrow_scope(["在庫管理/02_設計/a.docx", "在庫管理/03_開発/b.cbl"]) == "在庫管理"
    assert ae.narrow_scope(["会員窓口/a.docx", "共通運用/b.pdf"]) == "会員窓口"
    qs = [{"id": "A"}, {"id": "B"}]
    got = [(q["id"], s, d, r) for q, s, d, r in ae.plan(qs, ["narrow", "wide"], ["quick"], 2)]
    assert got[:3] == [("A", "narrow", "quick", 1), ("A", "narrow", "quick", 2), ("A", "wide", "quick", 1)]
    assert len(got) == 8


def test_render_md_does_not_carry_question_text_or_doc_names(tmp_path):
    turns = [{"qid": "PH-01", "kind": "phrase", "scope": "wide", "depth": "quick", "repeat": 1, "status": "answer",
              "times": {"final": 12.0}, "gold": {"n": 1, "cited": 1, "hit": True, "recall": 1.0},
              "tool_log": {"rows": 1, "by_tool": {"es_search": {"calls": 1, "ms_sum": 10, "ms_max": 10, "repeats": 0,
                                                                "errors": {}, "roles": {}}}},
              "shell": {"calls": 1, "programs": {"rg": 1}}}]
    md = aem.render_md({"回答の構成": "codex_ollama"}, turns, aem.summarize(turns), aem.totals(turns), ["注意"])
    assert "PH-01" in md and "es_search" in md and "| rg | 1 |" in md
    assert "解約" not in md and ".docx" not in md


def test_codex_bin_dir_requires_full_pinned_package_or_explicit_path(tmp_path, monkeypatch):
    monkeypatch.setattr(ae.sys, "platform", "darwin")
    pkg = tmp_path / "tools" / "codex"
    for rel in ("bin/codex", "bin/codex-code-mode-host", "codex-path/rg"):
        (pkg / rel).parent.mkdir(parents=True, exist_ok=True)
        (pkg / rel).write_text("")
        (pkg / rel).chmod(0o755)
    got, why = ae.codex_bin_dir(None, tmp_path)
    assert got is None and "bin/codex-exec-server" in why and "make codex-install" in why
    exec_server = pkg / "bin" / "codex-exec-server"
    exec_server.write_text("")
    exec_server.chmod(0o755)
    assert ae.codex_bin_dir(None, tmp_path) == (pkg / "bin", None)
    assert ae.codex_bin_dir("path", tmp_path) == (None, None)


def test_derived_rag_and_ocr_names_match_their_source():
    assert aem.doc_matches("会員窓口/01_業務/解約受付手順書.docx.rag.md", "会員窓口/01_業務/解約受付手順書.docx")
    assert aem.doc_matches("共通運用/エラー画面_夜間.png.ocr.md:4", "共通運用/エラー画面_夜間.png")


def test_doc_matches_by_path_not_by_file_name_alone():
    gold = "会員窓口/02_設計/料金表.xlsx"
    assert not aem.doc_matches("配送料金/02_設計/料金表.xlsx", gold)
    assert not aem.doc_matches("料金表.xlsx", gold)
    assert not aem.doc_matches("02_設計/料金表.xlsx", gold)
    assert aem.doc_matches("/abs/corpus/会員窓口/02_設計/料金表.xlsx", gold)
    assert aem.doc_matches("readme.docx", "readme.docx")
    assert not aem.doc_matches("会員窓口/readme.docx", "readme.docx")


def test_thread_with_parent_id_counts_as_child_even_without_subagent_mark():
    parent = _thread([_item(T0 + 3, "task_started"), _item(T0 + 13, "message", role="assistant")])
    child = _thread([_item(T0 + 1, "task_started"), _item(T0 + 2, "agent_message", message="y"),
                     _item(T0 + 40, "message", role="assistant")], parent_tid="p")
    assert aem.rollout_marks([parent, child])["task_started"] == T0 + 3
    assert aem.rollout_marks([parent, child])["first_agent_message"] is None
    assert aem.model_wait([parent, child]) == 10000
    assert aem.timeline([parent, child])["children"] == 1


def test_first_evidence_reads_only_successful_outputs_by_full_path():
    gold = ["会員窓口/01_業務/解約受付手順書.docx"]
    words = aem.needles(gold)
    err = {"Err": "failed"}
    th = _thread([
        _item(T0 + 1, "function_call", name="list_docs", arguments="{}"),             # call_id の無い一覧の呼び出し
        _item(T0 + 2, "mcp_tool_call_end", call_id="m", result=err,
              invocation={"tool": "read_doc", "arguments": {"doc": gold[0]}}),          # 失敗・引数にだけ資料名
        _item(T0 + 3, "function_call_output", call_id="e", output=json.dumps({"error": "x", "doc": gold[0]})),
        _item(T0 + 4, "function_call_output", call_id="f", output="解約受付手順書.docx:3: 解約"),   # ファイル名だけ
        _item(T0 + 5, "function_call_output", call_id="g", output="旧会員窓口/01_業務/解約受付手順書.docx"),
        _item(T0 + 6, "function_call_output", output="kb/会員窓口/01_業務/解約受付手順書.docx:3: 解約"),
    ])
    assert aem.first_evidence([th], words) == T0 + 6


def test_breakdown_counts_overlaps_once_and_keeps_children_apart():
    parent = _thread([
        _item(T0, "task_started"),
        _item(T0 + 10, "function_call", name="es_search", call_id="a"),
        _item(T0 + 10, "function_call", name="read_doc", call_id="b"),
        _item(T0 + 14, "function_call_output", call_id="a"),
        _item(T0 + 16, "function_call_output", call_id="b"),
        _item(T0 + 20, "function_call", name="exec_command", call_id="x", arguments='{"cmd": "rg y"}'),
        _item(T0 + 23, "mcp_tool_call_end", call_id="inner", invocation={"tool": "ripgrep_search"},
              duration={"secs": 2, "nanos": 0}),
        _item(T0 + 25, "function_call_output", call_id="x"),
        _item(T0 + 40, "message", role="assistant"),
    ])
    child = _thread([_item(T0 + 5, "function_call", name="es_search", call_id="c"),
                     _item(T0 + 35, "function_call_output", call_id="c")], parent_tid="p")
    calls = aem.ct.collect_calls([parent, child], 0, float("inf"))
    tool_iv, shell_iv = aem.call_intervals(calls, child=False)
    got = aem.breakdown(50000, aem.model_intervals([parent, child]), tool_iv, shell_iv)
    assert got == {"model": 58.0, "tools": 12.0, "shell": 10.0, "other": 20.0}
    assert sum(got.values()) == 100.0
    assert aem.call_intervals(calls, child=True) == ([(T0 + 5, T0 + 35)], [])


def test_run_codex_home_is_private_per_run_and_removed_even_on_failure(tmp_path):
    workdir = tmp_path / "work"
    (workdir / "codex-home").mkdir(parents=True)
    (workdir / "codex-home" / "auth.json").write_text("{}")
    run_dir = tmp_path / "work" / "answer-run" / "r1"
    run_dir.mkdir(parents=True)
    args = SimpleNamespace(turn_limit=60, openai_key_env=None)
    try:
        with ae.run_codex_home(run_dir) as home:
            assert (home.stat().st_mode & 0o777) == 0o700 and not any(home.iterdir())
            env = ae._run_env({"workdir": str(workdir), "embed": "none"}, args, run_dir, 1, None, home)
            assert env["CODEX_HOME"] == str(home)
            (home / "auth.json").write_text("{}")
            raise RuntimeError("止まった")
    except RuntimeError:
        pass
    assert not home.exists()


def test_cleanup_refuses_world_outside_own_prefix(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(ae.ilc, "main", lambda argv: calls.append(argv) or 0)
    monkeypatch.setattr(ae.ilc, "LOAD_DB", ae.ilc.LOAD_DB)
    monkeypatch.setattr(ae.ilc, "WORLD_PREFIX", ae.ilc.WORLD_PREFIX)
    (tmp_path / "state.json").write_text(json.dumps({"world": "test", "db": "sherpa_answer_eval"}))
    assert ae.cmd_cleanup(SimpleNamespace(workdir=str(tmp_path))) == 2 and calls == []
    (tmp_path / "state.json").write_text(json.dumps({"world": "answer-eval-1a2b3c4d", "db": "sherpa_answer_eval"}))
    assert ae.cmd_cleanup(SimpleNamespace(workdir=str(tmp_path))) == 0 and len(calls) == 1


def test_construct_settings_keep_existing_embed_catalog():
    current = {"model_catalog": {"ollama": {"embed": {"allowed": ["bge-m3"], "default": "bge-m3"},
                                            "chat": {"allowed": ["old"], "default": "old"},
                                            "codex": {"allowed": ["old"], "default": "old"}}}}
    sys_settings, _ = ae.construct_settings("codex_ollama", "gpt-oss:20b", "http://h:11434", current)
    cat = sys_settings["model_catalog"]
    assert cat["ollama"]["embed"] == {"allowed": ["bge-m3"], "default": "bge-m3"}
    assert cat["ollama"]["chat"]["default"] == "gpt-oss:20b" and cat["codex"]["codex"]["default"] == "gpt-oss:20b"
    assert model_catalog.codex_model("ollama", sys_settings) == "gpt-oss:20b"
    assert current["model_catalog"]["ollama"]["chat"]["default"] == "old"


def test_cited_gold_counts_other_sources_and_distractors_once():
    gold = ["貸出管理/06_ソース/cobol/CHGCALC.cbl"]
    names = ["貸出管理/06_ソース/cobol/CHGCALC.cbl", "請求管理/03_ソース/cobol/CHGCALC.cbl",
             "請求管理/03_ソース/cobol/CHGCALC.cbl.rag.md", "貸出管理/06_ソース/cobol/RNT0120.cbl"]
    got = aem.cited_gold(names, gold, ["請求管理/03_ソース/cobol/CHGCALC.cbl", "請求管理/03_ソース/jcl/SKYJ010.jcl"])
    assert (got["cited"], got["sources"], got["other"], got["distractors"]) == (1, 3, 2, 1)


def test_item_recall_counts_required_names_in_answer_text():
    items = [{"name": "CHGCALC", "required": True}, {"name": "RNT0160", "required": True},
             {"name": "RNT0120", "required": False}, {"name": "CHGCALC", "required": True}]
    assert aem.item_recall("CHGCALC と RNT0120 が呼ぶ", items) == {"required": 2, "found": 1, "recall": 0.5}
    assert aem.item_recall("x", None) is None


def test_narrow_scope_top_folder():
    assert ae.narrow_scope(["貸出管理/06_ソース/cobol/a.cbl", "貸出管理/03_詳細設計/b.docx"], top=True) == "貸出管理"


def test_input_parts_split_agents_sections_request_history_and_tools():
    agents = "# AGENTS.md instructions for /x\n\n<INSTRUCTIONS>\n前\n## 調べ方\nabc\n## 回答の形\nde\n</INSTRUCTIONS>"
    body = {"instructions": "x" * 10,
            "input": [{"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "<permissions instructions>ab"}]},
                      {"type": "message", "role": "user", "content": [{"type": "input_text", "text": agents}]},
                      {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<environment_context>e"}]},
                      {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "前の問い"}]},
                      {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "前の答え"}]},
                      {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "今の問い"}]}],
            "tools": [{"type": "function", "name": "es_search", "description": "d", "parameters": {}},
                      {"type": "namespace", "name": "mcp", "tools": [{"type": "function", "name": "read_doc"}]}]}
    parts = {p["part"]: p["chars"] for p in ae.cap.input_parts(body)}
    assert parts["基本の指示"] == 10 and parts["依頼文"] == 4 and parts["会話の履歴"] == 8
    assert parts["開発者の指示: <permissions instructions>"] == 28 and parts["文脈: <environment_context>"] == 22
    assert set(k for k in parts if k.startswith("AGENTS.md")) == {"AGENTS.md: 見出し", "AGENTS.md: 調べ方",
                                                                  "AGENTS.md: 回答の形"}
    assert "道具: es_search" in parts and "道具: mcp.read_doc" in parts
    est = ae.cap.with_tokens([{"part": "a", "chars": 300}, {"part": "b", "chars": 100}], 1000)
    assert [p["tokens_est"] for p in est["parts"]] == [750, 250] and est["total_chars"] == 400


def test_extra_env_reaches_children_and_refuses_secret_names(tmp_path):
    assert ae.parse_env_pairs(["SHERPA_CODEX_OUTPUT_SCHEMA=0", "A_B=x=y"]) == {"SHERPA_CODEX_OUTPUT_SCHEMA": "0", "A_B": "x=y"}
    for bad in (["OPENAI_API_KEY=x"], ["SOME_token=x"], ["DB_PASSWORD=x"], ["MY_SECRET_X=1"], ["NOEQUAL"], ["=1"]):
        try:
            ae.parse_env_pairs(bad)
        except SystemExit:
            continue
        raise AssertionError(bad)
    workdir = tmp_path / "work"
    run_dir = workdir / "answer-run" / "r1"
    run_dir.mkdir(parents=True)
    args = SimpleNamespace(turn_limit=60, openai_key_env=None, env=["SHERPA_CODEX_OUTPUT_SCHEMA=0"])
    with ae.run_codex_home(run_dir) as home:
        env = ae._run_env({"workdir": str(workdir), "embed": "none"}, args, run_dir, 1, None, home)
    assert env["SHERPA_CODEX_OUTPUT_SCHEMA"] == "0"


def test_stop_keeps_going_when_window_group_check_is_refused():
    class Window:
        def stop(self):
            raise PermissionError(1, "Operation not permitted")
    problems = []
    ae._stop({"window": Window(), "api": None, "worker": None}, problems)
    assert problems and "道具の窓口" in problems[0]


def test_input_parts_hide_agents_path_split_contents_and_tail_after_instructions():
    agents = "# AGENTS.md instructions for /Users/me/secret\n<INSTRUCTIONS>\n## 調べ方\nabc\n</INSTRUCTIONS>\n<environment_context>envx</environment_context>"
    body = {"input": [{"type": "message", "role": "user", "content": [
        {"type": "input_text", "text": agents}, {"type": "input_text", "text": "<skills_instructions>sk"},
        {"type": "input_text", "text": "今の問い"}]}]}
    parts = {p["part"]: p["chars"] for p in ae.cap.input_parts(body)}
    assert not any("/Users" in k or "secret" in k for k in parts)
    assert parts["文脈: <environment_context>"] == len("<environment_context>envx</environment_context>")
    assert parts["文脈: <skills_instructions>"] == 23 and parts["依頼文"] == 4
    assert "AGENTS.md: 調べ方" in parts


def test_proxy_refuses_chunked_and_answers_expect_continue():
    import http.client
    import socket
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    got = []

    class Up(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            got.append(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    up = HTTPServer(("127.0.0.1", 0), Up)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    try:
        with ae.cap.InputProxy(f"http://127.0.0.1:{up.server_address[1]}") as px:
            port = int(px.base_url.rsplit(":", 1)[1])
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            # ヘッダーだけで拒否される。拒否後の本文送信と切断を競合させない。
            c.putrequest("POST", "/v1/chat")
            c.putheader("Transfer-Encoding", "chunked")
            c.endheaders()
            assert c.getresponse().status == 411
            c.close()
            assert got == []
            sock = socket.create_connection(("127.0.0.1", port))
            body = b'{"messages":[]}'
            sock.sendall(b"POST /v1/chat HTTP/1.1\r\nHost: x\r\nExpect: 100-continue\r\nContent-Length: %d\r\n\r\n" % len(body))
            assert sock.recv(64).startswith(b"HTTP/1.0 100")
            sock.sendall(body)
            data = b""
            while chunk := sock.recv(4096):
                data += chunk
            assert b" 200 " in data.split(b"\r\n")[0] and got == [body]
    finally:
        up.shutdown()


def test_ratio_stats_keep_three_digits():
    rows = aem.summarize([{"scope": "s", "depth": "d", "gold": {"recall": 0.333}, "items": {"recall": 0.667}}])
    assert rows[0]["recall"]["median"] == 0.333 and rows[0]["item_recall"]["max"] == 0.667


def test_env_refuses_isolation_and_credential_names_and_cannot_override():
    for bad in ("SHERPA_PG_DSN=x", "CODEX_HOME=/x", "SHERPA_USERS_DIR=x", "SHERPA_KB_DIR=x", "SHERPA_DERIVED_DIR=x",
                "SHERPA_OBSERVATION_DIR=x", "RUN_DIR=x", "SHERPA_MCP_HTTP_PORT=1", "DB_PASS=x", "MY_AUTH=x", "X_CREDENTIAL=x"):
        try:
            ae.parse_env_pairs([bad])
        except SystemExit:
            continue
        raise AssertionError(bad)


def test_source_doc_ids_ignore_data_strings():
    ans = {"sources": [{"doc_id": "a/b.cbl"}, "c/d.cbl", {"title": "x"}], "data": {"candidates": [{"name": "zzz"}]}}
    assert ae._source_doc_ids(ans) == ["a/b.cbl", "c/d.cbl"]


def _mcp_item(ep, item_id, tool):
    return {"timestamp": _iso(ep), "type": "event_msg", "payload": {
        "type": "item_completed", "item": {
            "type": "McpToolCall", "id": item_id, "server": "sherpa", "tool": tool, "arguments": {},
            "status": "completed", "result": {"content": [{"type": "text", "text": "{}"}], "isError": False},
            "duration": {"secs": 0, "nanos": 200_000_000}}}}


def _iso(ep):
    return datetime.fromtimestamp(ep, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _rollout_calls(tmp_path, recs):
    """実物と同じ読み込み（read_threads）を通した呼び出しの列。"""
    path = tmp_path / "sessions" / "2026" / "12" / "16" / "rollout-t.jsonl"
    path.parent.mkdir(parents=True)
    meta = {"timestamp": _iso(T0), "type": "session_meta", "payload": {"id": "t"}}
    rows = [r if isinstance(r, dict) else {"timestamp": _iso(r[0]), "type": "response_item",
                                           "payload": {"type": r[1], **r[2]}} for r in recs]
    rows.sort(key=lambda r: r["timestamp"])
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in [meta, *rows]) + "\n", encoding="utf-8")
    return aem.ct.collect_calls(aem.ct.read_threads(tmp_path)[0], 0, float("inf"))


def test_code_mode_exec_is_counted_as_code_not_shell_and_inner_tools_as_tools(tmp_path):
    """luna 型: exec の中から 3 回呼んだ道具は道具 3・コードの実行 1・シェル 0。"""
    calls = _rollout_calls(tmp_path, [
        (T0 + 1, "custom_tool_call", {"name": "exec", "call_id": "c1", "input": "await tools.x()"}),
        _mcp_item(T0 + 2, "exec-a", "mcp__sherpa__list_docs"),
        _mcp_item(T0 + 3, "exec-b", "read_doc"),
        _mcp_item(T0 + 4, "exec-c", "read_doc"),
        (T0 + 5, "custom_tool_call_output", {"call_id": "c1", "output": [{"text": "Script completed"}]}),
    ])
    tools, shell = aem.call_stats(calls)
    assert {k: v["calls"] for k, v in tools.items()} == {"list_docs": 1, "read_doc": 2}
    assert shell["calls"] == 0
    assert aem.code_stats(calls)["calls"] == 1
    tool_iv, shell_iv = aem.call_intervals(calls, child=False)
    assert len(tool_iv) == 3 and shell_iv == []


def test_direct_calls_match_item_completed_by_call_id_and_shell_stays_shell(tmp_path):
    calls = _rollout_calls(tmp_path, [
        (T0 + 1, "function_call", {"name": "read_doc", "call_id": "k1", "namespace": "mcp__sherpa", "arguments": "{}"}),
        _mcp_item(T0 + 2, "k1", "read_doc"),
        (T0 + 3, "function_call_output", {"call_id": "k1", "output": "{}"}),
        (T0 + 4, "function_call", {"name": "exec_command", "call_id": "k2", "arguments": '{"cmd": "rg x"}'}),
        (T0 + 5, "function_call_output", {"call_id": "k2", "output": "Exit code: 0\n"}),
    ])
    tools, shell = aem.call_stats(calls)
    assert {k: v["calls"] for k, v in tools.items()} == {"read_doc": 1}
    assert shell["calls"] == 1 and aem.code_stats(calls)["calls"] == 0


def test_skill_read_output_is_not_a_directory_listing():
    payload = {"type": "function_call", "name": "exec_command",
               "arguments": json.dumps({"cmd": "cat .agents/skills/investigate-spec/SKILL.md"})}
    assert not aem._is_listing(payload)
    assert aem._output_texts({"type": "function_call_output", "output": [{"text": "仕様調査"}]}) == ["仕様調査"]


def test_dialog_counts_previous_positions_only_in_same_conversation():
    import pytest

    dialog = _load("answer_eval_dialog")
    hit = {"tool": "read_around", "status": "ok", "facts": {"read": ["a"], "got": [{"doc": "a", "r": "1-3"}]}}
    turns = []
    calls = {}
    for qid, cid, count in (("a", 1, 1), ("b", 1, 2), ("c", 2, 1)):
        rec = {"tools": count, "shell": 0, "input_all": count * 150, "rounds_all": count,
               "bad_lines": 0, "sherpa": {"read_around": count}}
        turns.append({"qid": qid, "status": "answer", "conversation_id": cid, "times": {"final": 1},
                      "reconcile": {"record": rec, "mismatches": []},
                      "metrics": {"completion": "complete", "tool_calls_total": 1, "api_rounds_total": 1,
                                  "input_tokens": 150, "cached_input_tokens": 75, "output_tokens": 10,
                                  "compactions_total": 0}})
        calls[qid] = [hit]
    rows = dialog.measure(turns, calls)
    assert [r["repeat"] for r in rows] == [0, 1, 0]
    assert sum(r["input_tokens"] for r in rows) == 450
    turns[1]["metrics"]["input_tokens"] = 300
    with pytest.raises(ValueError, match="input_tokens"):
        dialog.measure(turns, calls)
