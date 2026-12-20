"""出力の形をあとから付ける（`SHERPA_CODEX_LATE_SCHEMA_MODELS`）の契約。

調べる実行には `--output-schema` を付けず、調べ終えたら同じセッションを resume して形の指定つきで 1 回まとめる。
偽 codex は test_codex_auto_continue.py の多段階版を再利用する。
"""
from __future__ import annotations

import json
import os
import threading
import time

import pytest

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import test_codex_auto_continue as helper
import test_codex_output_schema as schema_helper

from sherpa import agents as A
from sherpa import codex_agents_md
from sherpa.providers.codex import continuation as CONT
from sherpa.providers.codex import late_schema as LS
from sherpa.providers.codex import plan_ledger

_MODEL = "example-model:27b"
_BODY = "調べた結果、対象の帳票は夜間のバッチ側のソースから出力されます。\n\n画面側の定数定義では区分ごとに出力先を切り替えています。"
_CLAIM = {"id": "c1", "status": "unknown", "text": "出力の時刻は不明。",
          "evidence_refs": [], "reason": "", "reason_code": "unexplored"}


def _shape_json(status: str, answer: str = "対象の帳票はバッチ側から出力されます。", next_step: str | None = None) -> str:
    return json.dumps({"status": status, "answer": answer, "next_step": next_step, "claims": [_CLAIM]},
                      ensure_ascii=False)


def _ollama():
    return A.CodexProvider(model=_MODEL, ollama_base_url="http://localhost:11434")


@pytest.fixture(autouse=True)
def _plan_main_style(monkeypatch):
    """Codex(Ollama) の標準モードと同じ調査の方式（計画書方式）で流す。"""
    monkeypatch.setattr(plan_ledger, "effective_style", lambda **_kw: "plan_main")


def _go(tmp_path, monkeypatch, steps, uid, *, prov=None, models=_MODEL, env=None):
    env = {"SHERPA_CODEX_AUTO_CONTINUE": "0", **(env or {})}
    if models is not None:
        env[LS.ENV_MODELS] = models
    return schema_helper._go(tmp_path, monkeypatch, steps, uid, 31000, env=env, prov=prov or _ollama())


def _fenced(text: str) -> str:
    return "```json\n" + text + "\n```"


def _spy_agents_md(monkeypatch) -> list[str]:
    """ターン中に書かれた AGENTS.md の中身を控える。"""
    written: list[str] = []
    orig = codex_agents_md.write_agents_md

    def _spy(authoring, *args, **kw):
        orig(authoring, *args, **kw)
        written.append((authoring / "AGENTS.md").read_text(encoding="utf-8"))

    monkeypatch.setattr(codex_agents_md, "write_agents_md", _spy)
    return written


def _has_schema(argv) -> bool:
    return "--output-schema" in argv


def _is_shape(argv) -> bool:
    return _has_schema(argv) and "resume" in argv and argv[-1].startswith((LS.SHAPE_PROMPT, LS.SHAPE_PROMPT_FULL))


def _investigate(tid: str, text: str = _BODY, **kw) -> dict:
    """調べる実行: 最後の回答を出して終わる（Codex は最後の回答を `-o` にも書く）。"""
    return {"thread_id": tid, "agent_messages": [text], "last_message": text, "usage": helper._usage(), **kw}


def _shape(tid: str, text: str, **kw) -> dict:
    return {"thread_id": tid, "agent_messages": [text], "usage": helper._usage(), **kw}


def test_enabled_investigates_without_schema_then_shapes_with_resume(tmp_path, monkeypatch):
    steps = [_investigate("TH-LATE-1"), _shape("TH-LATE-1", _shape_json("final"))]
    env, calls = _go(tmp_path, monkeypatch, steps, "late-on")
    assert [_has_schema(c) for c in calls] == [False, True]
    assert _is_shape(calls[1]) and calls[1][calls[1].index("resume") + 1] == "TH-LATE-1"
    assert env["body"] == _BODY
    assert [c["id"] for c in env["data"]["claims"]] == ["c1"]
    assert env["activity"]["settings"]["late_schema"] is True


def test_enabled_does_not_ask_the_investigation_to_answer_in_the_item_form(tmp_path, monkeypatch):
    """形の指定が無い調べる実行に項目の形で返せと頼むと、モデルが項目名や JSON を文章として書き、それが回答の本文に出る。"""
    written = _spy_agents_md(monkeypatch)
    _go(tmp_path, monkeypatch, [_investigate("TH-LATE-MD"), _shape("TH-LATE-MD", _shape_json("final"))], "late-md")
    assert written
    for text in written:
        assert "- 最終応答は `status`" not in text
        assert "最終応答の `answer`" not in text and codex_agents_md._LATE_SCHEMA_PLAN_ANSWER_HEAD in text
        assert codex_agents_md._LOCAL_BODY_ONLY in text
        assert "evidence_kinds" not in text and "`claims`" not in text


@pytest.mark.parametrize("models", [None, "", "other-model:8b, example-model", "example-model:27b-q4"])
def test_not_listed_keeps_schema_on_every_run(tmp_path, monkeypatch, models):
    steps = [_investigate("TH-LATE-OFF", schema_helper._sj2("final", "確認した結果です。", [_CLAIM]))]
    (tmp_path / "on").mkdir()
    (tmp_path / "base").mkdir()
    written = _spy_agents_md(monkeypatch)
    env, calls = _go(tmp_path / "on", monkeypatch, steps, "late-off", models=models)
    assert written and all("- 最終応答は `status`" in t and codex_agents_md._PLAN_ANSWER_HEAD in t
                           and codex_agents_md._LOCAL_BODY_ONLY not in t for t in written)
    _, base_calls = _go(tmp_path / "base", monkeypatch, steps, "late-off-base", models=None)
    assert all(_has_schema(c) for c in calls)
    assert len(calls) == len(base_calls)
    assert not any(_is_shape(c) for c in calls)
    assert "late_schema" not in env["activity"]["settings"]


def test_openai_config_ignores_model_list(tmp_path, monkeypatch):
    steps = [_investigate("TH-LATE-OPENAI", schema_helper._sj2("final", "確認した結果です。", [_CLAIM]))]
    env, calls = _go(tmp_path, monkeypatch, steps, "late-openai", prov=A.CodexProvider(model=_MODEL))
    assert all(_has_schema(c) for c in calls)
    assert not any(_is_shape(c) for c in calls)
    assert "late_schema" not in env["activity"]["settings"]


@pytest.mark.parametrize("next_tid,repeat", [("TH-LATE-IP", 0), ("TH-LATE-NEW", 1)])
def test_in_progress_shape_continues_without_schema_then_shapes_again(tmp_path, monkeypatch, next_tid, repeat):
    steps = [_investigate("TH-LATE-IP", "途中までの内容です。"),
             _shape("TH-LATE-IP", _shape_json("in_progress", "途中です。", "呼び出し元を調べる")),
             _investigate(next_tid, tool_ids=["t1"]),
             _shape(next_tid, _shape_json("final"))]
    env, calls = _go(tmp_path, monkeypatch, steps, "late-ip", env={"SHERPA_CODEX_AUTO_CONTINUE": "1"})
    assert [_has_schema(c) for c in calls] == [False, True, False, True]
    assert _is_shape(calls[1]) and _is_shape(calls[3])
    rules = codex_agents_md.deferred_schema_instructions(True, None)
    assert "evidence_kinds" in rules
    assert [c[-1].count(rules) for c in calls] == [0, 1, 0, repeat]
    assert calls[2][-1] == CONT._CONTINUE_PROMPT
    assert env["body"] == _BODY


def test_ask_user_question_skips_shape(tmp_path, monkeypatch):
    question = helper._question("late-q1", "どちらの帳票ですか")
    steps = [_investigate("TH-LATE-ASK", "どちらの帳票か確かめます。",
                          facts=[{"tool": "ask_user", "facts": {"ask": question}}]),
             _shape("TH-LATE-ASK", _shape_json("final"))]
    argv_log = schema_helper._setup(tmp_path, monkeypatch, steps, "users_late-ask")
    monkeypatch.setenv(LS.ENV_MODELS, _MODEL)
    events = helper._run(_ollama(), helper._ctx(uid="late-ask", conversation_id=31001))
    calls = helper._read_argv_log(argv_log)
    assert [q["interaction_id"] for q in helper._questions(events)] == ["late-q1"]
    assert len(calls) == 1 and not _has_schema(calls[0])


def test_question_asked_by_the_shape_run_does_not_replace_the_answer(tmp_path, monkeypatch):
    question = helper._question("late-shape-q", "どの帳票ですか")
    steps = [_investigate("TH-LATE-SHAPE-ASK"),
             _shape("TH-LATE-SHAPE-ASK", _shape_json("final"),
                    facts=[{"tool": "ask_user", "attempt": 2, "facts": {"ask": question}}])]
    argv_log = schema_helper._setup(tmp_path, monkeypatch, steps, "users_late-shape-ask")
    monkeypatch.setenv(LS.ENV_MODELS, _MODEL)
    events = helper._run(_ollama(), helper._ctx(uid="late-shape-ask", conversation_id=31001))
    assert len(helper._read_argv_log(argv_log)) == 2
    assert helper._questions(events) == []
    assert next(e["env"] for e in events if e.get("type") == "_result")["body"] == _BODY


def test_stopped_turn_skips_shape(tmp_path, monkeypatch):
    steps = [_investigate("TH-LATE-STOP", sleep=30), _shape("TH-LATE-STOP", _shape_json("final"))]
    argv_log = schema_helper._setup(tmp_path, monkeypatch, steps, "users_late-stop")
    monkeypatch.setenv(LS.ENV_MODELS, _MODEL)
    ctx = helper._ctx(uid="late-stop", conversation_id=31002)
    ctx.stop_event = threading.Event()
    events: list = []
    th = threading.Thread(target=lambda: events.extend(_ollama().run(ctx)), daemon=True)
    th.start()
    deadline = time.time() + 10
    while time.time() < deadline and not helper._read_argv_log(argv_log):
        time.sleep(0.05)
    ctx.stop_event.set()
    th.join(timeout=10)
    assert not th.is_alive()
    assert len(helper._read_argv_log(argv_log)) == 1


@pytest.mark.parametrize("label,step", [
    ("broken_json", {"agent_messages": ['{"status":"final","answer":"短い結論","next_step":']}),
    ("nonzero_exit", {"agent_messages": [], "exit_code": 1}),
])
def test_broken_shape_shows_investigated_body(tmp_path, monkeypatch, label, step):
    steps = [_investigate("TH-LATE-BAD"), {"thread_id": "TH-LATE-BAD", "usage": helper._usage(), **step}]
    env, calls = _go(tmp_path, monkeypatch, steps, f"late-bad-{label}")
    assert _is_shape(calls[1])
    assert env["body"] == _BODY
    assert "{" not in env["headline"] and '"status"' not in env["headline"]


def test_fenced_json_investigation_with_broken_shape_does_not_show_raw_json(tmp_path, monkeypatch):
    steps = [_investigate("TH-LATE-FENCE", _fenced(schema_helper._sj2("final", _BODY, [_CLAIM]))),
             {"thread_id": "TH-LATE-FENCE", "usage": helper._usage(), "agent_messages": ['{"status":"final","answer":']}]
    env, calls = _go(tmp_path, monkeypatch, steps, "late-fence-bad")
    assert _is_shape(calls[1])
    assert env["body"] == _BODY


@pytest.mark.parametrize("label,code", [
    ("python", "```python\nprint('対象の帳票')\n```"),
    ("shell_block", "```bash\n{\n  echo start\n}\n```"),
    ("json_then_prose", "```json\n{\"timeout\": 30}\n```\n\n上の値が設定です。"),
    ("two_blocks", "```json\n{\"timeout\": 30}\n```\n\n```json\n{\"answer\": \"別の例\"}\n```"),
])
def test_fenced_code_that_is_not_a_single_json_block_stays_as_the_answer(tmp_path, monkeypatch, label, code):
    steps = [_investigate("TH-LATE-CODE", code), _shape("TH-LATE-CODE", _shape_json("final", "まとめた結論です。"))]
    env, _calls = _go(tmp_path, monkeypatch, steps, f"late-code-{label}")
    assert env["body"] == code


def test_fenced_json_investigation_is_not_recorded_raw_as_partial_answer(tmp_path, monkeypatch):
    steps = [_investigate("TH-LATE-FPART", _fenced(schema_helper._sj2("final", _BODY, [_CLAIM]))),
             _shape("TH-LATE-FPART", _shape_json("final", "短い結論です。"))]
    schema_helper._setup(tmp_path, monkeypatch, steps, "users_late-fpart")
    monkeypatch.setenv(LS.ENV_MODELS, _MODEL)
    events = helper._run(_ollama(), helper._ctx(uid="late-fpart", conversation_id=31004))
    partials = [e["text"] for e in events if isinstance(e, dict) and e.get("type") == "answer_partial"]
    assert partials == [_BODY]


@pytest.mark.parametrize("investigated,expected", [
    (json.dumps({"result": "見つかりました"}, ensure_ascii=False), "まとめた結論です。"),
    (json.dumps({"status": "final", "answer": _BODY}, ensure_ascii=False), _BODY),
    ('{"status":"final","answer":"' + _BODY.replace("\n", "\\n") + '"', _BODY),
    (_fenced(schema_helper._sj2("final", _BODY, [_CLAIM])), _BODY),
    ("```\n" + json.dumps({"status": "final", "answer": _BODY}, ensure_ascii=False), _BODY),
    (_fenced(json.dumps({"result": "見つかりました"}, ensure_ascii=False)), "まとめた結論です。"),
])
def test_json_like_investigation_message_uses_its_answer_or_shape_answer(tmp_path, monkeypatch, investigated, expected):
    steps = [_investigate("TH-LATE-JSON", investigated),
             _shape("TH-LATE-JSON", _shape_json("final", "まとめた結論です。"))]
    env, calls = _go(tmp_path, monkeypatch, steps, "late-json")
    assert _is_shape(calls[1])
    assert env["body"] == expected


def test_investigation_that_already_returns_a_valid_final_is_not_shaped(tmp_path, monkeypatch):
    steps = [_investigate("TH-LATE-SELF", schema_helper._sj2("final", _BODY, [_CLAIM])),
             _shape("TH-LATE-SELF", _shape_json("in_progress", "途中です。", "続きを調べる"))]
    env, calls = _go(tmp_path, monkeypatch, steps, "late-self")
    assert len(calls) == 1 and not _has_schema(calls[0])
    assert env["body"] == _BODY
    assert [c["id"] for c in env["data"]["claims"]] == ["c1"]


def test_in_progress_shape_at_continue_limit_keeps_investigated_body(tmp_path, monkeypatch):
    steps = [_investigate("TH-LATE-LIMIT"),
             _shape("TH-LATE-LIMIT", _shape_json("in_progress", "短い途中の結論です。", "続きを調べる"))]
    env, calls = _go(tmp_path, monkeypatch, steps, "late-limit")
    assert len(calls) == 2 and _is_shape(calls[1])
    assert _BODY in env["headline"] and "短い途中の結論です。" not in env["headline"]


@pytest.mark.parametrize("label,last_run", [
    ("broken_json", {"agent_messages": ['{"status":"final","answer":"短い結論","next_step":']}),
    ("nonzero_exit", {"agent_messages": [], "exit_code": 1}),
])
def test_broken_shape_after_a_continuation_shows_the_latest_investigated_body(tmp_path, monkeypatch, label, last_run):
    tid = f"TH-LATE-STALE-{label}"
    steps = [_investigate(tid, "途中までの内容です。"),
             _shape(tid, _shape_json("in_progress", "途中です。", "呼び出し元を調べる")),
             _investigate(tid, tool_ids=["t1"]),
             {"thread_id": tid, "usage": helper._usage(), **last_run}]
    env, calls = _go(tmp_path, monkeypatch, steps, f"late-stale-{label}", env={"SHERPA_CODEX_AUTO_CONTINUE": "1"})
    assert len(calls) == 4 and _is_shape(calls[3])
    assert env["body"] == _BODY
    assert not env["data"].get("claims")


@pytest.mark.parametrize("label,first", [
    ("after_in_progress", True),
    ("first_body", False),
])
def test_progress_only_continuation_after_a_broken_shape_keeps_the_investigated_body(tmp_path, monkeypatch, label, first):
    tid = f"TH-LATE-NOTE-{label}"
    broken = {"thread_id": tid, "usage": helper._usage(), "agent_messages": ['{"status":"final","answer":']}
    steps = [*([_investigate(tid, "途中までの内容です。"),
                _shape(tid, _shape_json("in_progress", "途中です。", "呼び出し元を調べる"))] if first else []),
             _investigate(tid, tool_ids=["t1"]), broken,
             {"thread_id": tid, "usage": helper._usage(), "agent_messages": ["次に呼び出し元を確認します。"], "tool_ids": ["t2"]},
             broken]
    env, calls = _go(tmp_path, monkeypatch, steps, f"late-note-{label}",
                     env={"SHERPA_CODEX_AUTO_CONTINUE": "2" if first else "1"})
    assert len(calls) == len(steps)
    assert env["body"] == _BODY


def test_last_message_wins_over_an_earlier_in_progress_message_of_the_same_run(tmp_path, monkeypatch):
    steps = [{"thread_id": "TH-LATE-SAME", "usage": helper._usage(), "last_message": _BODY,
              "agent_messages": [_shape_json("in_progress", "途中です。", "呼び出し元を調べる"), _BODY]},
             {"thread_id": "TH-LATE-SAME", "usage": helper._usage(), "agent_messages": ['{"status":"final","answer":']}]
    env, calls = _go(tmp_path, monkeypatch, steps, "late-same")
    assert len(calls) == 2 and env["body"] == _BODY
    assert not env["data"].get("claims")


@pytest.mark.parametrize("label,progress_only", [("alone", False), ("then_progress_note", True)])
def test_truncated_investigation_body_keeps_the_truncated_notice(tmp_path, monkeypatch, label, progress_only):
    cut = '{"status":"final","answer":"調査の結果、対象の帳票は'
    tid = f"TH-LATE-CUT-{label}"
    broken = {"thread_id": tid, "usage": helper._usage(), "agent_messages": ['{"status":"final","answer":']}
    note = {"thread_id": tid, "usage": helper._usage(), "agent_messages": ["次に呼び出し元を確認します。"], "tool_ids": ["t2"]}
    steps = [_investigate(tid, cut), broken, *([note, broken] if progress_only else [])]
    env, calls = _go(tmp_path, monkeypatch, steps, f"late-cut-{label}",
                     env={"SHERPA_CODEX_AUTO_CONTINUE": "1" if progress_only else "0"})
    assert len(calls) == len(steps)
    assert env["body"] == "調査の結果、対象の帳票は"
    assert "truncated" in [n["kind"] for n in env["notices"]]


def test_truncated_investigation_body_keeps_the_notice_when_the_shape_run_succeeds(tmp_path, monkeypatch):
    cut = '{"status":"final","answer":"調査の結果、対象の帳票は'
    steps = [_investigate("TH-LATE-CUT-OK", cut), _shape("TH-LATE-CUT-OK", _shape_json("final"))]
    env, calls = _go(tmp_path, monkeypatch, steps, "late-cut-ok")
    assert len(calls) == 2
    assert env["body"] == "調査の結果、対象の帳票は"
    assert "truncated" in [n["kind"] for n in env["notices"]]


def _headline_state(answers, valid_from, *, msgs=(), partial=""):
    from types import SimpleNamespace
    return SimpleNamespace(_structured_answers=answers, _structured_answers_valid_from=valid_from, _agent_msgs=list(msgs),
                           _agent_partial=partial, _attempt_msgs_start=0, _answer_notices=[], _candidate_pick=None)


def _answer(status, text, cut=False, msg_idx=None):
    return {"status": status, "answer": text, "next_step": None, "claims": [], **({"cut": True} if cut else {}),
            **({"msg_idx": msg_idx} if msg_idx is not None else {})}


def _kinds(st):
    return [n[0] for n in st._answer_notices if isinstance(n, tuple)]


_CUT_RAW = '{"status":"final","answer":"続きは'
_CUT_SAME = '{"status":"final","answer":"対象は3件です。'


@pytest.mark.parametrize("label,answers,valid_from,kw,expected", [
    ("rejected_final_cut", [_answer("final", "切れた本文", True)], 1, {}, ["ledger_unfinished", "truncated"]),
    ("rejected_final_cut_in_progress_followup",
     [_answer("final", "確定済みの本文"), _answer("in_progress", "続きの切れた本文", True)], 1, {},
     ["ledger_unfinished", "partial_followup", "truncated"]),
    # 差し戻した後に届いた途中で切れた final は、差し戻した final より優先する
    ("rejected_final_cut_raw_partial_followup", [_answer("final", "確定済みの本文")], 1, {"partial": _CUT_RAW},
     ["truncated"]),
    ("rejected_final_cut_raw_message_followup", [_answer("final", "確定済みの本文")], 1, {"msgs": [_CUT_RAW]},
     ["truncated"]),
    ("rejected_final_not_cut", [_answer("final", "本文")], 1, {}, ["ledger_unfinished"]),
    ("rejected_final_plain_followup", [_answer("final", "本文")], 1, {"partial": "次に確認します。"},
     ["ledger_unfinished", "partial_followup"]),
    ("in_progress_cut", [_answer("in_progress", "切れた本文", True)], 0, {}, ["truncated"]),
    ("final_cut", [_answer("final", "切れた本文", True)], 0, {}, ["truncated"]),
    ("final_not_cut", [_answer("final", "本文")], 0, {}, []),
    # 過去の切れた出力と本文が同じだけの、完全な final には注記を付けない
    ("complete_final_with_the_same_body_as_an_earlier_cut_output",
     [_answer("in_progress", "対象は3件です。", True), _answer("final", "対象は3件です。")], 0, {"msgs": [_CUT_SAME]}, []),
    ("rejected_final_followup_candidate_wins_over_an_earlier_cut_raw_output",
     [_answer("final", "確定済みの本文"), _answer("in_progress", "対象は3件です。")], 1, {"msgs": [_CUT_SAME]},
     ["ledger_unfinished", "partial_followup"]),
    ("rejected_final_followup_cut_candidate_wins_over_a_complete_raw_output",
     [_answer("final", "確定済みの本文"), _answer("in_progress", "対象は3件です。", True)], 1,
     {"msgs": ['{"status":"in_progress","answer":"対象は3件です。","next_step":null,"claims":[]}']},
     ["ledger_unfinished", "partial_followup", "truncated"]),
    # 差し戻す前の出力（調査本文 A・まとめる実行の切れた B と正常な final C）は、差し戻し後の続きではない
    ("outputs_before_the_rejection_are_not_followup",
     [_answer("final", "調査本文 A", msg_idx=2)], 1,
     {"msgs": ["調査本文 A", _CUT_SAME, '{"status":"final","answer":"対象は3件です。","next_step":null,"claims":[]}']},
     ["ledger_unfinished"]),
    ("outputs_after_the_rejection_are_followup",
     [_answer("final", "調査本文 A", msg_idx=0)], 1, {"msgs": ["調査本文 A", _CUT_SAME]}, ["truncated"]),
    ("rejected_complete_final_with_the_same_body_as_a_cut_output",
     [_answer("final", "対象は3件です。")], 1, {"msgs": [_CUT_SAME]}, ["truncated"]),
])
def test_every_answer_exit_notes_a_cut_body(label, answers, valid_from, kw, expected):
    from sherpa.providers.codex import turn_candidates as TC
    st = _headline_state(answers, valid_from, **kw)
    assert TC._pick_structured_body(st).text
    assert sorted(_kinds(st)) == sorted(expected)


def test_continuation_with_only_a_structured_progress_message_keeps_the_investigated_body(tmp_path, monkeypatch):
    tid = "TH-LATE-PROGRESS-ONLY"
    progress = {"thread_id": tid, "usage": helper._usage(), "tool_ids": ["t1"],
                "agent_messages": [_shape_json("in_progress", "短い途中の結論です。", "呼び出し元を調べる")]}
    steps = [_investigate(tid), _shape(tid, _shape_json("in_progress", "途中です。", "呼び出し元を調べる")),
             progress, {"thread_id": tid, "usage": helper._usage(), "agent_messages": ['{"status":"final","answer":']}]
    env, calls = _go(tmp_path, monkeypatch, steps, "late-progress-only", env={"SHERPA_CODEX_AUTO_CONTINUE": "1"})
    assert len(calls) == 4
    # まとめる実行が in_progress とした本文は途中の回答なので、注記に残して Sherpa の一覧にする
    assert _BODY in next(n["text"] for n in env["notices"] if n["kind"] == "partial_followup")
    assert "listing_failed" in [n["kind"] for n in env["notices"]]


def test_last_message_that_repeats_an_earlier_final_keeps_the_followup_after_it(tmp_path, monkeypatch):
    """-o が先の final と同じとき、その final の位置から数える（後の切れた final は差し戻した final より優先する）。"""
    from types import SimpleNamespace
    from sherpa.providers.codex import turn_candidates as TC
    a = _shape_json("final", "対象は3件です。")
    st = SimpleNamespace(_schema_on=True, _schema_v2=True, _structured_answers=[], _agent_msgs=[a, _CUT_RAW],
                         _attempt_msgs_start=0, _attempt_no=1, _agent_partial="", _candidate_pick=None, _answer_notices=[],
                         _stale_last_message=None, _last_message_path=tmp_path / "o")
    (tmp_path / "o").write_text(a, encoding="utf-8")
    TC._update_structured_state(st)
    assert [x["msg_idx"] for x in st._structured_answers] == [0, 0]
    st._structured_answers_valid_from = len(st._structured_answers)
    assert TC._pick_structured_body(st).text == "続きは"
    assert sorted(n[0] for n in st._answer_notices if isinstance(n, tuple)) == ["truncated"]


def test_shape_answer_is_not_streamed_as_partial_answer(tmp_path, monkeypatch):
    steps = [_investigate("TH-LATE-PART"), _shape("TH-LATE-PART", _shape_json("final", "短い結論です。"))]
    schema_helper._setup(tmp_path, monkeypatch, steps, "users_late-part")
    monkeypatch.setenv(LS.ENV_MODELS, _MODEL)
    events = helper._run(_ollama(), helper._ctx(uid="late-part", conversation_id=31003))
    partials = [e["text"] for e in events if isinstance(e, dict) and e.get("type") == "answer_partial"]
    assert _BODY in partials and "短い結論です。" not in partials


def test_error_event_with_normal_exit_still_shapes_right_after(tmp_path, monkeypatch):
    steps = [_investigate("TH-LATE-ERR", extra_events=[{"type": "error", "message": "一時的な通知"}]),
             _shape("TH-LATE-ERR", _shape_json("final"))]
    env, calls = _go(tmp_path, monkeypatch, steps, "late-err", env={"SHERPA_CODEX_AUTO_CONTINUE": "2"})
    assert len(calls) == 2 and _is_shape(calls[1])
    assert env["body"] == _BODY


def test_silent_continuation_keeps_the_earlier_investigated_body(tmp_path, monkeypatch):
    steps = [_investigate("TH-LATE-SILENT"),
             _shape("TH-LATE-SILENT", _shape_json("in_progress", "途中です。", "呼び出し元を調べる")),
             {"thread_id": "TH-LATE-SILENT", "agent_messages": [], "usage": helper._usage(), "tool_ids": ["t1"]},
             _shape("TH-LATE-SILENT", _shape_json("final", "短い結論です。"))]
    env, calls = _go(tmp_path, monkeypatch, steps, "late-silent", env={"SHERPA_CODEX_AUTO_CONTINUE": "1"})
    assert [_has_schema(c) for c in calls] == [False, True, False, True]
    assert env["body"] == _BODY


def test_resume_fallback_does_not_carry_the_failed_session_body(tmp_path, monkeypatch):
    steps = [{"last_message": "古いセッションの文章です。", "exit_code": 1, "no_tools": True},
             {"thread_id": "TH-LATE-FRESH", "agent_messages": [], "usage": helper._usage(), "tool_ids": ["t1"]},
             _shape("TH-LATE-FRESH", _shape_json("final", "新しいセッションの結論です。"))]
    argv_log = schema_helper._setup(tmp_path, monkeypatch, steps, "users_late-fresh")
    monkeypatch.setenv(LS.ENV_MODELS, _MODEL)
    monkeypatch.setenv("SHERPA_CODEX_AUTO_CONTINUE", "0")
    ctx = helper._ctx(uid="late-fresh", conversation_id=31004, codex_session_id="SID-LATE-STALE")
    env = helper._result_env(helper._run(_ollama(), ctx))
    calls = helper._read_argv_log(argv_log)
    assert "resume" in calls[0] and "resume" not in calls[1] and _is_shape(calls[2])
    assert env["body"] == "新しいセッションの結論です。"


def test_tool_zero_nudge_does_not_carry_the_rejected_body(tmp_path, monkeypatch):
    monkeypatch.setattr(plan_ledger, "effective_style", lambda **_kw: "json")
    steps = [_investigate("TH-LATE-ZERO", "調べずに書いた文章です。", no_tools=True),
             _shape("TH-LATE-ZERO", schema_helper._sj("final", "調べずに書いた結論です。")),
             {"thread_id": "TH-LATE-ZERO", "agent_messages": [], "usage": helper._usage(), "tool_ids": ["t1"]},
             _shape("TH-LATE-ZERO", schema_helper._sj("final", "調べ直した結論です。"))]
    env, calls = _go(tmp_path, monkeypatch, steps, "late-zero", env={"SHERPA_CODEX_OUTPUT_SCHEMA": "1"})
    assert [_has_schema(c) for c in calls] == [False, True, False, True]
    assert calls[2][-1] == CONT._TOOL_ZERO_PROMPT
    assert codex_agents_md.deferred_schema_instructions(False, None) in calls[1][-1]
    assert all("`claims`" not in calls[i][-1] for i in (1, 3))
    assert env["body"] == "調べ直した結論です。"


def test_progress_note_without_a_final_message_is_not_used_as_the_answer(tmp_path, monkeypatch):
    """調べる実行が途中経過しか出さずに終わったら（Codex の最終メッセージは空）、まとめる実行に本文を書かせて、それを回答にする。"""
    steps = [{"thread_id": "TH-LATE-NOTE", "agent_messages": ["念のため関連する資料を確認します。"],
              "tool_ids": ["t1"], "last_message": "", "usage": helper._usage(),
              "extra_events": [{"type": "item.completed", "item": {"id": "f1", "type": "file_change", "status": "completed"}}]},
             _shape("TH-LATE-NOTE", _shape_json("final", "まとめる実行が書いた回答の本文です。"))]
    env, calls = _go(tmp_path, monkeypatch, steps, "late-note")
    assert len(calls) == 2 and calls[1][-1].startswith(LS.SHAPE_PROMPT_FULL)
    assert "evidence_kinds" in calls[1][-1]
    assert env["body"] == "まとめる実行が書いた回答の本文です。"


def test_final_message_asks_shape_for_a_short_conclusion(tmp_path, monkeypatch):
    steps = [_investigate("TH-LATE-SHORT"), _shape("TH-LATE-SHORT", _shape_json("final"))]
    _, calls = _go(tmp_path, monkeypatch, steps, "late-short")
    assert calls[1][-1].startswith(LS.SHAPE_PROMPT)
