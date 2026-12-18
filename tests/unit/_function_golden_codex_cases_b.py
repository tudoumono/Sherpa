"""回答の実行の流れの固定のケースの続き（準備・継続・後始末・回答の組み立て）。`CASES_B` は `_function_golden_cases_codex_turn.py` が合わせる。"""
from __future__ import annotations

from _function_golden_codex_steps import (
    ANSWER, CID, DOC_SPEC, DOC_STD, DOC_TAX, GOOD, JCL, SRC_BILL, SRC_TAX, case, claim, cmd, complete_ledger, final,
    final1,
    ledger_item, manifest, mcp, msg, ok_item, one, recon, refs_block, review, step, thread, turn, usage)

_SANDBOX = "sherpa.providers.codex.sandbox"
_RECORDS = "sherpa.store.investigation_records"
_PROGRESS = "まず資料を確認します。"
_PROGRESS2 = "次に影響範囲を確認します。"
_PLAN_OPEN = "## 前提\n架空の前提です\n## 母集団\n- [ ] a · program · 締めの処理 · 要: source\n## 結論\n途中の結果です [a]。\n"
_PLAN_DONE = _PLAN_OPEN.replace("- [ ]", "- [x]").replace("## 結論", f"    - source: {SRC_BILL}:12\n## 結論")


def _ls(tid, *lines, **kw):
    """会話を続けられる起動 1 回（`thread.started` と道具 1 回を先に出す）。"""
    return step(thread(tid), cmd("rg 締め", id=f"c-{tid}"), mcp("ledger_status", {}, id=f"s-{tid}"), *lines, usage(), **kw)


def _ledger_turn(*steps, **spec):
    return turn(*steps, conversation_id=CID, **spec)


def _two_items(done_b=False, **review_kw):
    items = {"a": ok_item("a"), "b": ok_item("b") if done_b else ledger_item("b", "in_progress")}
    return {"manifest": manifest("a", "b"), "items": items, "reviews": [review(**review_kw)] if review_kw else []}


def _stale_tmp(run_dir):
    (run_dir / ".tmp").mkdir()
    (run_dir / ".tmp" / "stale.txt").write_text("前の残り", encoding="utf-8")
    (run_dir / "old_note.md").write_text("実行の前からあるファイル", encoding="utf-8")


def _personal_files(users):
    files = users / "golden-u1" / "workspace" / "files"
    files.mkdir(parents=True)
    (files / "メモ.txt").write_text("締めの手順のメモ", encoding="utf-8")
    (files / "予定.md").write_text("# 予定", encoding="utf-8")


def _files_symlink(users):
    ws = users / "golden-u1" / "workspace"
    ws.mkdir(parents=True)
    (users.parent / "elsewhere").mkdir()
    (ws / "files").symlink_to(users.parent / "elsewhere")


def _existing_report(users):
    files = users / "golden-u1" / "workspace" / "files"
    files.mkdir(parents=True)
    (files / "report.md").write_text("前に作った報告", encoding="utf-8")


_CHILD_ROLLOUT = {"2026/11/01/rollout-child.jsonl": [
    {"type": "session_meta", "payload": {"id": "child-9", "parent_thread_id": "th-z", "thread_source": "subagent"}}]}
_MARP_DECK = "---\nmarp: true\n---\n# 締めの流れ\n"
_CALLS = [{"tool": "ripgrep_search", "status": "ok", "count": 2, "ms": 4, "args": {"query": "締め"},
           "docs": [{"doc": SRC_BILL, "range": "10-12", "rank": 1}, {"doc": SRC_TAX, "range": "3", "rank": 2}]},
          {"tool": "read_doc", "status": "ok", "count": 1, "ms": 2, "args": {"doc": DOC_SPEC},
           "docs": [{"doc": DOC_SPEC, "range": "1-40"}]},
          {"tool": "glob_search", "status": "ok", "count": 1, "ms": 1, "args": {"query": "*.jcl"},
           "docs": [{"doc": JCL}]}]
_CALL_TOOLS = (mcp("ripgrep_search", {"query": "締め"}, id="k1"), mcp("read_doc", {"doc_id": DOC_SPEC}, id="k2"),
               mcp("glob_search", {"name_pattern": "*.jcl"}, id="k3"))
_FACTS = [{"tool": "graph_neighbors", "facts": {"fault": "graph_unavailable"}},
          {"tool": "es_search", "facts": {"fault": "es_unavailable"}},
          {"tool": "es_search", "facts": {"fault": "es_unavailable"}},
          {"tool": "read_doc", "facts": {"limits": ["tool_result_clipped"]}},
          {"tool": "read_doc", "facts": {"limits": ["tool_result_clipped"]}},
          {"tool": "read_doc", "facts": {"limits": ["total_budget_hit"]}},
          {"tool": "ripgrep_search", "facts": {"limits": ["search_truncated"]}},
          {"tool": "ripgrep_search", "facts": {"limits": ["tool_calls_exhausted"]}},
          {"tool": "read_doc", "facts": {"limits": ["coverage_write_failed"]}},
          {"tool": "read_doc", "facts": {"read": [DOC_TAX]}}, {"tool": "xlsx_sheets", "facts": {"listed": [DOC_STD]}},
          {"tool": "xlsx_sheets", "facts": {"listed": [DOC_TAX]}},
          "壊れた行", "[1]"]
_CLAIMS = [claim("c1", refs=(SRC_BILL,), item_ids=["a"]), claim("c2", kinds=("spec_doc",), refs=(DOC_SPEC,)),
           claim("c3", status="inferred", refs=(), kinds=(), reason="設計書の書き方から推した"),
           claim("c4", status="unknown", refs=(), kinds=(), reason="見つからない", reason_code="not_found_in_scope"),
           {"id": "c5", "status": "confirmed"}]
_RECON = [recon(), recon("税率", "mismatch", source_ref=f"{SRC_TAX}:99999"), recon("帳票", "spec_missing", spec_ref=""),
          {"item": "", "verdict": "match"}, recon("端数", "source_missing", spec_ref="存在しない.md:1")]
_MENTION_BODY = ("締めは `TAXCALC.cbl` と「税計算仕様書.md」を使い、" + JCL + " から動きます。"
                 "「どこにも無い資料.md」と `NIGHTLY.jcl` も見ました。")
_REF_ODD = ANSWER + "\n\n参照した資料:\n- " + SRC_BILL + "\n- 4期/存在しない設計書.md\n- 4期/03_開発/.env\n- personal:メモ.txt\n- 自由な説明の行"
_PLAN_PERSONAL = _PLAN_DONE.replace("途中の結果です [a]。", "途中の結果です [a]。`personal:メモ.txt` と `TAXCALC.cbl` も見ました。")
_PLAN_LAYER = _PLAN_DONE.replace("途中の結果です [a]。", "途中の結果です [a]。「請求機能設計書.md」も見ました。")
_MANY_REFS = ANSWER + refs_block(*[f"4期/存在しない設計書{i:03d}.md" for i in range(105)])
_PREAMBLE = "点検しました。前回の回答を答え直します。\n\n" + GOOD

CASES_B = {
    # ── prepare_run ──
    "schema_env_unset": one(cmd("rg 締め"), msg(final(GOOD)), usage(), schema=None),
    "layer_refused_without_sandbox": one(msg(final(GOOD)), sandbox="0", scope_meta={"layer": "code"}),
    "layer_both_without_sandbox": one(cmd("rg 締め"), msg(final(GOOD)), usage(), sandbox="0", scope_meta={"layer": "both"}),
    "sandbox_off_answer": one(cmd("rg 締め"), msg(final(GOOD)), usage(), sandbox="0", personal=True,
                              personal_files=["メモ.txt"], before=_personal_files),
    "plain_mode_answer": one(cmd("rg 締め"), msg(GOOD), usage(), settings={"codex_mode": "plain"}),
    "plain_mode_direct_read_failed": one(msg(GOOD), settings={"codex_mode": "plain"},
                                         kwdefaults=[(_SANDBOX, "_enumerate_sensitive", {"max_hits": 200, "max_files": 1})]),
    "direct_read_failed_standard": one(cmd("rg 締め"), msg(final(GOOD)), usage(),
                                       kwdefaults=[(_SANDBOX, "_enumerate_sensitive", {"max_hits": 200, "max_files": 1})]),
    "files_dir_symlink": one(cmd("rg 締め"), msg(final(GOOD)), usage(), before=_files_symlink),
    "author_files_dir_symlink": one(cmd("ls"), msg(final("作成しました。")), usage(), lens="author", before=_files_symlink,
                                    step_kw={"files": {"report.md": "# 報告"}}),
    "stale_tmp_in_run_dir": one(cmd("rg 締め"), msg(final(GOOD)), usage(), run_dir_hook=_stale_tmp),
    "personal_only_turn": one(
        mcp("personal_read", {"id": "personal:メモ.txt"}, id="p1",
            result={"rel_path": "メモ.txt", "text": "締めの手順のメモ"}),
        msg(GOOD + "\n- personal:メモ.txt"), usage(), personal=True, personal_only=True,
        personal_files=["メモ.txt", "予定.md"], before=_personal_files),
    "personal_only_resumed": one(
        thread("th-po"), mcp("personal_read", {"id": "personal:メモ.txt"}, id="p1",
                             result={"rel_path": "メモ.txt", "text": "締めの手順のメモ"}),
        msg(GOOD + "\n- personal:メモ.txt"), usage(), personal=True, personal_only=True,
        personal_files=["メモ.txt", "予定.md"], before=_personal_files, conversation_id=CID, codex_session_id="th-po",
        history=[{"role": "user", "content": "前の質問"}, {"role": "assistant", "content": "前の答え"}]),
    "personal_files_offered": one(
        mcp("personal_search", {"query": "締め"}, id="p1", result={"hits": [{"rel_path": "メモ.txt"}]}),
        cmd("rg 締め"), msg(final(GOOD)), usage(), personal=True, personal_files=["メモ.txt", "予定.md"],
        before=_personal_files, step_kw={"facts": [{"tool": "personal_read", "facts": {"personal_read": ["予定.md"]}}]}),
    "personal_list_unreadable": one(cmd("rg 締め"), msg(final(GOOD)), usage(), personal=True, personal_files="raise",
                                    before=_personal_files),
    "personal_facts_given": one(cmd("rg 締め"), msg(final(GOOD)), usage(), personal=True,
                                personal_facts="メモ.txt: 締めは月末"),
    "doc_focus_quick_investigate": one(cmd("rg 締め"), msg(final(GOOD)), usage(), lens="investigate", doc_focus=True,
                                       scope_meta={"depth_profile": "quick"}),
    "layer_docs_scope_no_source": one(mcp("read_doc", {"doc_id": DOC_SPEC}), msg(final(GOOD)), usage(),
                                      scope_meta={"layer": "docs", "scope_paths": ["4期/02_設計"]}),
    "scope_subfolder_refs_outside": one(cmd("rg 締め"), msg(final(GOOD)), usage(),
                                        scope_meta={"scope_paths": ["4期/03_開発"], "layer": "code"}),
    "busy_conversation": one(msg(final(GOOD)), conversation_id=CID, hold_conversation=CID),
    "conversation_deleted": one(msg(final(GOOD)), conversation_id=CID, owns=False),
    "conversation_check_fails_open": one(cmd("rg 締め"), msg(final(GOOD)), usage(), conversation_id=CID, owns="raise"),
    "history_without_session": one(cmd("rg 締め"), msg(final(GOOD)), usage(),
                                   history=[{"role": "user", "content": "前の質問"}, {"role": "assistant", "content": "前の答え"}]),
    # ── _continue_until_done ──
    "tool_zero_nudge_then_tools": case(turn(
        step(thread("th-z"), msg(final1(GOOD)), usage()), step(thread("th-z"), cmd("rg 締め"), msg(final1("調べ直した答え。")), usage()),
        conversation_id=CID), schema=1),
    "ledger_tools_only_counts_as_unused": case(turn(
        step(thread("th-lt"), mcp("ledger_status", {}, id="s1"), msg(final1(GOOD)), usage()),
        step(thread("th-lt"), cmd("rg 締め"), msg(final1(GOOD)), usage()), conversation_id=CID), schema=1),
    "tool_zero_but_progress": case(turn(
        step(thread("th-zp"), msg(_PROGRESS), usage()), step(thread("th-zp"), cmd("rg 締め"), msg(GOOD), usage()),
        conversation_id=CID), schema=0),
    "no_thread_no_continue": case(turn(step(cmd("ls"), msg(_PROGRESS), usage()), conversation_id=CID), schema=0),
    "partial_then_continue": case(turn(
        step(thread("th-pp"), cmd("ls"), msg(_PROGRESS), msg("次に締めの処理を調べます。", id="m2", etype="item.updated")),
        step(thread("th-pp")), conversation_id=CID), schema=0),
    "auto_continue_file_change_counts": case(turn(
        step(thread("th-fc"), cmd("ls"), msg(_PROGRESS)),
        step(thread("th-fc"), {"type": "item.completed", "item": {"id": "f1", "type": "file_change"}}, msg(_PROGRESS2)),
        step(thread("th-fc"), cmd("rg 締め"), msg(GOOD)), conversation_id=CID), schema=0),
    "last_message_stale_kept": case(turn(
        step(thread("th-st"), cmd("ls"), msg(_PROGRESS), o="次に請求の流れを確認します。", ro_tmp=True),
        step(thread("th-st"), cmd("rg 締め"), msg(_PROGRESS2)), conversation_id=CID), schema=0,
        env={"SHERPA_CODEX_AUTO_CONTINUE": "1"}),
    "tool_zero_still_none": case(turn(step(thread("th-z"), msg(final1(GOOD)), usage()), conversation_id=CID), schema=1),
    "tool_zero_child_rollout": case(turn(step(thread("th-z"), msg(final1(GOOD)), usage(), sessions=_CHILD_ROLLOUT),
                                         conversation_id=CID), schema=1),
    "auto_continue_plain_twice": case(turn(
        step(thread("th-p"), cmd("ls"), msg(_PROGRESS), usage()), step(thread("th-p"), cmd("rg 締め"), msg(_PROGRESS2)),
        step(thread("th-p"), cmd("rg 請求"), msg(GOOD), usage(200, 40, 60, 8)), conversation_id=CID), schema=0),
    "auto_continue_limit": case(turn(step(thread("th-q"), cmd("ls"), msg(_PROGRESS)), conversation_id=CID), schema=0,
                                env={"SHERPA_CODEX_AUTO_CONTINUE": "1"}),
    "auto_continue_without_tools_stops": case(turn(
        step(thread("th-u"), cmd("ls"), msg(_PROGRESS)), step(thread("th-u"), msg(_PROGRESS2)), conversation_id=CID),
        schema=0),
    "schema_in_progress_then_final": case(turn(
        step(thread("th-s"), cmd("ls"), msg(final1("調べています", status="in_progress", next_step="ソースを読む"))),
        step(thread("th-s"), cmd("rg 締め"), msg(final1(GOOD))), conversation_id=CID), schema=1),
    "resume_fails_then_fresh": case(turn(
        step(exit=1), step(thread("th-new"), cmd("rg 締め"), msg(final1(GOOD)), usage()),
        conversation_id=CID, codex_session_id="th-old",
        history=[{"role": "user", "content": "前の質問"}, {"role": "assistant", "content": "前の答え"}]), schema=1),
    "resume_usage_difference": case(turn(
        step(thread("th-r"), cmd("rg 締め"), msg(final1(GOOD)), usage(300, 50, 80, 10)), conversation_id=CID,
        codex_session_id="th-r", usage_prev_total={"session_id": "th-r", "input_tokens": 100, "cached_input_tokens": 20,
                                                   "output_tokens": 30, "reasoning_output_tokens": 2}), schema=1),
    "wall_clock_hit": one(cmd("rg 締め"), msg(final("途中まで")), step_kw={"hang": 60},
                          env={"SHERPA_CODEX_WALL_CLOCK_LIMIT_S": "5"}),
    "tool_zero_nudge_then_in_progress": case(turn(
        step(thread("th-z"), msg(final1(GOOD)), usage()),
        step(thread("th-z"), cmd("rg 締め"), msg(final1("調べています", status="in_progress", next_step="ソースを読む"))),
        step(thread("th-z"), cmd("rg 請求"), msg(final1("調べ直した答え。")), usage()), conversation_id=CID), schema=1),
    "tool_zero_nudge_no_output_progress": case(turn(
        step(thread("th-zn"), msg(GOOD), usage()), step(o="次に請求の流れを確認します。"),
        step(thread("th-zn"), cmd("rg 締め"), msg(GOOD)), conversation_id=CID), schema=0),
    "tool_zero_broken_rollout_while_progress": case(turn(
        step(thread("th-z"), msg(_PROGRESS), usage(), sessions={"2026/11/01/rollout-broken.jsonl": ["{壊れた行"]}),
        conversation_id=CID), schema=0,
        env={"SHERPA_CODEX_AUTO_CONTINUE": "0"}),
    "plan_style_open": case(_ledger_turn(_ls("th-pl", msg(final("途中の結論です。")), plan_md=_PLAN_OPEN)), style="plan_main"),
    "plan_style_done": case(_ledger_turn(_ls("th-pd", msg(final(GOOD)), plan_md=_PLAN_DONE)), style="plan_main"),
    # ── close_session ──
    "question_with_created_files": one(
        thread("th-q"), cmd("rg 締め"), mcp("ask_user", {"prompt": "対象の月は？"}, id="q1"), usage(),
        step_kw={"files": {"メモ.md": "作りかけ", "sub/表.csv": "a,b"}, "hang": 30}),
    "question_with_eval_dir": one(
        thread("th-q"), cmd("rg 締め"), mcp("ask_user", {"prompt": "対象の月は？"}, id="q1"), usage(),
        step_kw={"hang": 30}, conversation_id=CID, env={"SHERPA_LEDGER_EVAL_DIR": "{tmp}/users/eval"}),
    "files_in_impact_turn": one(cmd("rg 締め"), msg(final(GOOD)), usage(), lens="impact",
                                step_kw={"files": {"out.md": "本文"}}),
    "plain_answer_trailing_progress": one(cmd("rg 締め"), msg(ANSWER + _PROGRESS2), usage(), schema=0),
    "question_with_old_file": one(
        thread("th-q"), cmd("rg 締め"), mcp("ask_user", {"prompt": "対象の月は？"}, id="q1"), usage(),
        step_kw={"files": {"メモ.md": "作りかけ"}, "hang": 30}, run_dir_hook=_stale_tmp),
    "two_files_in_non_author_turn": one(cmd("rg 締め"), msg(final(GOOD)), usage(),
                                        step_kw={"files": {"out.md": "本文", "表.csv": "a,b"}}),
    "calls_only_record": one(*_CALL_TOOLS, msg(final1(GOOD)), usage(), step_kw={"calls": _CALLS}, schema=1,
                             message="締めに関わるソースを一覧で", conversation_id=CID),
    "calls_only_record_trimmed": one(*_CALL_TOOLS, msg(final1(GOOD)), usage(), step_kw={"calls": _CALLS}, schema=1,
                                     consts=[(_RECORDS, "MAX_RECORD_BYTES", 600)], conversation_id=CID),
    "calls_lost_without_conversation": one(*_CALL_TOOLS, msg(final1(GOOD)), usage(), step_kw={"calls": _CALLS}, schema=1),
    "ledger_record_trimmed_with_broken_calls": case(_ledger_turn(
        _ls("th-t", *_CALL_TOOLS, msg(final(GOOD, claims=[claim(item_ids=["a"])])), ledger=complete_ledger(),
            calls=[*_CALLS, "{壊れた行"]),
        _ls("th-t", msg(final(GOOD, claims=[claim(item_ids=["a"])])))), consts=[(_RECORDS, "MAX_RECORD_BYTES", 900)]),
    "review_preamble_removed": one(cmd("rg 締め"), msg(_PREAMBLE), usage(), schema=0),
    "answer_with_nonzero_exit": one(cmd("rg 締め"), msg(final(GOOD)), step_kw={"exit": 1}),
    "files_in_non_author_turn": one(cmd("rg 締め"), msg(final(GOOD)), usage(), step_kw={"files": {"out.md": "本文"}}),
    "author_files_marp_ok": one(cmd("ls"), msg(final("作成しました。", claims=_CLAIMS[:2])), usage(), lens="author", marp="ok",
                                message="締めの流れの資料を作って",
                                step_kw={"files": {"report.md": "# 報告", "deck.md": _MARP_DECK}}),
    "author_marp_fails": one(cmd("ls"), msg(final("作成しました。")), usage(), lens="author", marp="fail",
                             step_kw={"files": {"deck.md": _MARP_DECK}}),
    "author_marp_missing": one(cmd("ls"), msg(final("作成しました。")), usage(), lens="author",
                               step_kw={"files": {"deck.md": _MARP_DECK}}),
    "author_record_fails": one(cmd("ls"), msg(final("作成しました。")), usage(), lens="author", record_fails=True,
                               step_kw={"files": {"report.md": "# 報告"}}),
    "author_name_taken": one(cmd("ls"), msg(final("作成しました。")), usage(), lens="author", before=_existing_report,
                             live_names={"report_1.md"}, step_kw={"files": {"report.md": "# 新しい報告"}}),
    "last_message_file_only": one(cmd("rg 締め"), usage(), step_kw={"o": GOOD}, schema=0),
    "last_message_cleanup_fails": case(turn(
        step(thread("th-x"), cmd("ls"), msg(_PROGRESS), o_dir=True), step(thread("th-x"), cmd("rg 締め"), msg(GOOD)),
        conversation_id=CID), schema=0),
    # ── assemble_result ──
    "refs_unverified_sensitive_personal": one(cmd("rg 締め"), msg(final(_REF_ODD)), usage()),
    "mentions_in_body": one(cmd("rg 締め"), mcp("read_doc", {"doc_id": DOC_SPEC}),
                            msg(final(_MENTION_BODY + refs_block(DOC_SPEC))), usage(),
                            consts=[("sherpa.providers.codex.turn_finish", "MENTION_MAX", 2)]),
    "make_sources_raises_first": one(cmd("rg 締め"), msg(final(GOOD)), usage(), sources="raise1"),
    "make_sources_raises_second": one(cmd("rg 締め"), msg(final(_MENTION_BODY + refs_block(DOC_SPEC))), usage(),
                                      sources="raise2"),
    "no_make_sources": one(cmd("rg 締め"), msg(final(_MENTION_BODY + refs_block(DOC_SPEC))), usage(), sources=None),
    "claims_gate_and_ledger": case(_ledger_turn(
        _ls("th-g", msg(final(GOOD, claims=_CLAIMS[:4])), ledger=_two_items(done_b=True, terminal_count=2)),
        _ls("th-g", msg(final(GOOD, claims=_CLAIMS[:4]))))),
    "claims_omitted_items": case(_ledger_turn(
        _ls("th-h", msg(final(GOOD, claims=[claim(item_ids=["a"])])), ledger=_two_items(done_b=True, terminal_count=2)),
        _ls("th-h", msg(final(GOOD, claims=[claim(item_ids=["a"])]))))),
    "claims_invalid_and_omitted": case(_ledger_turn(
        _ls("th-io", msg(final(GOOD, claims=[claim(item_ids=["a"]), _CLAIMS[4]])),
            ledger=_two_items(done_b=True, terminal_count=2)),
        _ls("th-io", msg(final(GOOD, claims=[claim(item_ids=["a"]), _CLAIMS[4]]))))),
    "plan_and_body_outside_layer": case(_ledger_turn(
        _ls("th-pb", msg(final("締めは「税計算仕様書.md」の通りです。" + refs_block(SRC_BILL))), plan_md=_PLAN_LAYER),
        scope_meta={"layer": "code"}), style="plan_main"),
    "claims_invalid_with_ledger": case(_ledger_turn(
        _ls("th-e", msg(final(GOOD, claims=_CLAIMS)), ledger=complete_ledger()), _ls("th-e", msg(final(GOOD, claims=_CLAIMS))))),
    "reconciliation_rows": one(cmd("rg 締め"), msg(final(GOOD, reconciliation=_RECON)), usage(),
                               consts=[("sherpa.providers.codex.structured", "_RECON_MAX_ROWS", 3)]),
    "reconciliation_one_unverified": one(cmd("rg 締め"), msg(final(GOOD, reconciliation=[
        recon(spec_ref=f"{DOC_SPEC}:1", source_ref=f"{SRC_TAX}:99999")])), usage()),
    "author_body_mentions": one(cmd("ls"), msg(final(_MENTION_BODY + refs_block(DOC_SPEC))), usage(), lens="author",
                                message="締めの流れの資料を作って"),
    "mentions_outside_layer": one(cmd("rg 締め"), msg(final(_MENTION_BODY + "`MISSING.cbl` も見ました。" + refs_block(SRC_BILL))),
                                  usage(), scope_meta={"layer": "code"}),
    "many_ref_lines": one(cmd("rg 締め"), msg(final(_MANY_REFS)), usage()),
    "plan_conclusion_personal_ref": case(_ledger_turn(_ls("th-pp", msg(final(GOOD)), plan_md=_PLAN_PERSONAL)),
                                         style="plan_main"),
    "reconciliation_all_verified": one(cmd("rg 締め"), msg(final(GOOD, reconciliation=[
        recon(spec_ref=f"{DOC_SPEC}:1", source_ref=f"{SRC_BILL}:1")])), usage()),
    "unanswered_tools_only": one(cmd("rg 締め"), mcp("read_doc", {"doc_id": DOC_SPEC}), usage()),
    "sidecar_limits_and_errors": one(cmd("rg 締め"), msg(final(GOOD)), usage(), step_kw={"facts": _FACTS}),
    "sidecar_reingest_error": one(cmd("rg 締め"), msg(final(GOOD)), usage(),
                                step_kw={"facts": [{"tool": "graph_neighbors", "facts": {"fault": "graph_reingest_required"}},
                                                   {"tool": "graph_neighbors", "facts": {"fault": "graph_unavailable"}}]}),
    "impact_list_from_calls": one(
        mcp("graph_impact", {"canonical_id": "BILLGEN"}, id="k1", result={"count": 1, "impact": [{"path": SRC_TAX,
                                                                                                 "canonical_id": "TAXCALC"}]}),
        msg(final(GOOD)), usage(), lens="impact", message="BILLGEN の影響先", conversation_id=CID,
        step_kw={"calls": [{"tool": "graph_impact", "status": "ok", "count": 1, "ms": 3, "args": {"canonical_id": "BILLGEN"}}],
                 "graph": [{"call_id": "c1-1", "tool": "graph_impact", "complete": False, "limits": [{"kind": "depth"}],
                            "start": {"name": "BILLGEN", "path": SRC_BILL, "cid": "BILLGEN"}, "count": 2,
                            "rows": [{"name": "TAXCALC", "path": SRC_TAX, "cid": "TAXCALC", "distance": 1},
                                     {"name": "NIGHTLY", "path": JCL, "cid": "NIGHTLY", "distance": 2}]}]}),
    # ── 回答の種類（作成とそれ以外の分かれ目） ──
    "author_plan_conclusion": case(_ledger_turn(
        _ls("th-ap", msg(final("作成しました。" + refs_block(SRC_BILL))), plan_md=_PLAN_LAYER), lens="author"),
        style="plan_main"),
    "author_tool_zero": case(turn(
        step(thread("th-az"), msg(final1("作成しました。")), usage()),
        step(thread("th-az"), cmd("ls"), msg(final1("作成しました。")), usage()), conversation_id=CID, lens="author"), schema=1),
    "author_plain_mode": one(cmd("ls"), msg("作成しました。"), usage(), lens="author", settings={"codex_mode": "plain"},
                             step_kw={"files": {"report.md": "# 報告"}}),
    "author_plain_doc_focus": one(cmd("ls"), msg("作成しました。"), usage(), lens="author", doc_focus=True,
                                  settings={"codex_mode": "plain"}),
    "author_quick_doc_focus": one(cmd("ls"), msg(final("作成しました。")), usage(), lens="author", doc_focus=True,
                                  scope_meta={"depth_profile": "quick"}, settings={"depth_base_codex_reasoning": "high"}),
    "author_graph_calls": one(
        mcp("graph_impact", {"canonical_id": "BILLGEN"}, id="k1", result={"count": 1, "impact": [{"path": SRC_TAX,
                                                                                                 "canonical_id": "TAXCALC"}]}),
        msg(final("作成しました。")), usage(), lens="author", conversation_id=CID,
        step_kw={"calls": [{"tool": "graph_impact", "status": "ok", "count": 1, "ms": 3, "args": {"canonical_id": "BILLGEN"}}],
                 "graph": [{"call_id": "c1-1", "tool": "graph_impact", "complete": True,
                            "start": {"name": "BILLGEN", "path": SRC_BILL, "cid": "BILLGEN"}, "count": 1,
                            "rows": [{"name": "TAXCALC", "path": SRC_TAX, "cid": "TAXCALC", "distance": 1}]}]}),
    "impact_untraced": one(cmd("rg 締め"), msg(final(GOOD)), usage(), lens="impact", conversation_id=CID),
    "chat_lens_turn": one(cmd("rg 締め"), msg(final(_MENTION_BODY + refs_block(DOC_SPEC))), usage(), lens="chat",
                          conversation_id=CID, step_kw={"files": {"report.md": "# 報告"}}),
    "unknown_lens_turn": one(msg(final1(GOOD)), usage(), lens="zzz", conversation_id=CID,
                             settings={"depth_base_codex_reasoning": "high"}, scope_meta={"depth_profile": "quick"}),
    # 道具のサーバー（HTTP の窓口・窓口と鍵の台帳は偽物）
    "mcp_http_answer": one(cmd("rg 締め"), msg(final(GOOD)), usage(), conversation_id=CID),
    "mcp_http_sandbox_off_answer": one(cmd("rg 締め"), msg(final(GOOD)), usage(), sandbox="0"),
}

SLOW_B = {"wall_clock_hit"}
