"""架空の登録先と調査台帳で時間切れ後の引き継ぎを確かめる。"""
import time
from threading import Event
from types import SimpleNamespace

import pytest

from sherpa import chat_history, chat_prepare, mcp_server, path_rules, research_resume, retrieval_ledger
from sherpa import store, tool_call_log, worlds
from sherpa.ingest import resolve_settings
from sherpa.providers.codex.provider import CodexProvider
from sherpa.providers.codex import plan_ledger
from sherpa.publication import binding, manifest, sources
from sherpa.store import investigation_records

_SCOPE = chat_prepare._resolve_scope("", "demo", ["src"])
_PLAN = """## 母集団
- [x] a · program · 入力 · 要: source
    - source: src/demo.cbl:1
- [ ] b · program · 出力 · 要: source
## 結論
途中の推測です [a]。
"""


def _record(tool, args, result):
    detail = mcp_server._coverage_detail(tool, args)
    row = tool_call_log.summarize_result(tool, args, result, "error" in result, detail)
    got, _ = retrieval_ledger.got_facts(tool, result)
    return {"tool": tool, "args": detail, "facts": {"got": got}, **row}


@pytest.fixture
def interrupted(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    doc = src / "demo.cbl"
    doc.write_text("sample")
    log = tool_call_log.MergedCallLog()
    log.rows.append(_record("read_doc", {"doc_id": "src/demo.cbl", "start_line": 1},
                            {"doc_id": "src/demo.cbl", "start_line": 1, "end_line": 1, "text": "sample"}))
    st = SimpleNamespace(_rules=path_rules.EMPTY, sp=["src"], _layer=None, codex_home=tmp_path, call_log=log,
                         _mcp_read_docs=["src/demo.cbl"], _plan_final=plan_ledger.parse_plan(_PLAN))
    user = {"role": "user", "status": "active"}
    rows = [{"id": 1, "role": "user", "content": "入出力は？", "sent_to": "openai"},
            {"id": 2, "role": "assistant", "content": "途中", "question_id": "1",
             "timed_out": True, "completion": "failed"}]
    monkeypatch.setattr(store, "recent_messages", lambda cid, limit: rows)
    monkeypatch.setattr(store, "get_system_settings", dict)
    monkeypatch.setattr(store, "get_user", lambda uid: user)
    monkeypatch.setattr(store, "owns_conversation", lambda uid, cid: uid == "demo" and cid == 5)
    monkeypatch.setattr(store, "conversation_is_personal_tainted", lambda cid: False)
    monkeypatch.setattr(store, "list_shares_for_conversation", lambda uid, cid: [])
    monkeypatch.setattr(investigation_records, "get_investigation_turn",
                        lambda *args: {"personal": False, "question": rows[0]["content"], "lens": "impact"})
    record = {"extras": {"resume_notes": research_resume.notes(st)}}
    monkeypatch.setattr(investigation_records, "get_investigation_record",
                        lambda mid: {"conversation_id": 5, "detail": record["extras"]})
    with worlds.pin_world_root("demo", tmp_path), resolve_settings.pinned("demo", settings=resolve_settings.normalize({})):
        sig, files, access = manifest.scan("demo")
        slot = {"id": "one", "status": "ready", "sig": sig, "access": access, "slot": "A"}
        from sherpa.publication import state
        monkeypatch.setattr(state, "files", lambda *args: files)
        with binding.select("demo", slot):
            with sources.checking("demo"):
                research_resume.remember(record, "demo", 5, "openai", _SCOPE, False, CodexProvider(system_settings={}))
            assert "research_resume" in record["extras"]
            yield SimpleNamespace(user=user, doc=doc, slot=slot, rows=rows, st=st)


def _turn(message="続きを調べてください", target="openai", scope=_SCOPE, stop=None, personal=False, uid="demo", cid=5):
    turn = {"target": target, "provider": CodexProvider(system_settings={}), "history": chat_history._history_pairs(cid, target),
            "session_id": "old", "usage_prev_total": 20, "stop_headline": None}
    with sources.checking("demo"):
        research_resume.prepare(turn, message, uid, cid, scope, personal, stop)
    assert turn["drop_session"] and turn["session_id"] is None and turn["usage_prev_total"] is None
    return turn


def test_explicit_followup_only(interrupted):
    other = _turn("新しい質問です")
    assert not other["history"] and not other["stop_headline"]
    turn = _turn()
    assert turn["stop_headline"] is None
    question, summary = turn["history"]
    assert question["content"] == "入出力は？"
    import json
    notes = json.loads(summary["content"])
    assert notes["確認済みの項目と原本"] == [["入力", ["src/demo.cbl:1"]]]
    assert notes["未確認"] == ["出力"]
    assert "途中" not in summary["content"]


@pytest.mark.parametrize("change", ["replace", "permission", "publication", "stop", "manual", "share",
                                    "scope", "target", "user", "conversation", "personal"])
def test_no_send_when_context_changes(interrupted, change, monkeypatch):
    args = {}
    if change == "replace":
        interrupted.doc.write_text("edited")
    elif change == "permission":
        interrupted.user["status"] = "disabled"
    elif change == "publication":
        interrupted.slot["id"] = "two"
    elif change == "manual":
        interrupted.rows[-1]["completion"] = "stopped"
    elif change == "stop":
        args["stop"] = Event()
        args["stop"].set()
    elif change == "share":
        monkeypatch.setattr(store, "list_shares_for_conversation", lambda *args: [{}])
    else:
        args = {"scope": {"scope": dict(_SCOPE, scope_paths=["other"])}, "target": {"target": "ollama"},
                "user": {"uid": "other"}, "conversation": {"cid": 6}, "personal": {"personal": True}}[change]
    turn = _turn(**args)
    assert turn["stop_headline"] and not turn["history"]


def test_opened_path_does_not_confirm_unread_lines(interrupted):
    st = interrupted.st
    st._plan_final = plan_ledger.parse_plan(_PLAN.replace("demo.cbl:1", "demo.cbl:1, 3-4"))
    doc = {"doc_id": "src/demo.cbl"}
    st.call_log.rows.extend([
        _record("read_around", dict(doc, line=3, window=1), dict(doc, text="2: x\n3: y")),
        _record("ripgrep_search", {"query": "z"}, {"hits": [dict(doc, line=4, text="z")]}),
        _record("read_doc", dict(doc, start_line=4), {"error": "not_found"}),
        _record("read_around", dict(doc, line=4), dict(doc, text="4: z", partial_line=True)),
    ])
    notes = research_resume.notes(st)
    assert notes["確認済みの項目と原本"] == []
    assert notes["未確認"] == ["入力", "出力"]
    st.call_log.rows.append(_record("read_around", dict(doc, line=4), dict(doc, text="4: z")))
    assert research_resume.notes(st)["未確認"] == ["出力"]


def test_hidden_reference_blocks_resume(interrupted):
    interrupted.st._mcp_read_docs.append("src/.env")
    assert research_resume.notes(interrupted.st) is None


def test_deadline_keeps_plan_in_private_record_without_an_extra_attempt(tmp_path, monkeypatch):
    import test_codex_write_stage as stage

    monkeypatch.setattr(store, "get_world_root", lambda world: None)
    stage._deadline_passed(monkeypatch)
    stage._refused_once(monkeypatch)
    events, env, calls = stage.G._t(tmp_path, monkeypatch, [
        stage.G._st("TH-D", plan_md=stage.G._PLAN_OPEN, no_tools=True)
    ], "demo-timeout", 33700, env={"style": "plan_main"})
    assert len(calls) == 1 and env["limits"]["write_stage_refused"]
    assert "resume_notes" not in env
    result = next(e for e in events if e["type"] == "_result")
    assert result["investigation_record"]["extras"]["resume_notes"]["未確認"] == ["架空対象"]


@pytest.mark.parametrize("changed", [False, True])
def test_stream_dispatches_once_or_blocks_before_provider(interrupted, monkeypatch, changed):
    from tests.unit.test_chat_service import _mock_store_no_db
    from tests.unit.test_chat_service import _turn as stream

    saved = _mock_store_no_db(monkeypatch)
    monkeypatch.setattr(store, "recent_messages", lambda cid, limit: interrupted.rows)
    monkeypatch.setattr(store, "get_session", lambda cid: ("old", "openai"))
    provider = CodexProvider(system_settings={})
    calls = []

    def run(ctx):
        calls.append(ctx)
        return iter(())

    monkeypatch.setattr(provider, "run", run)
    stream("続き", world="demo", user_id="demo", conversation_id=5, provider=provider,
           settings={"agent": "codex", "codex_model_provider": "openai"}, sys_settings={}, scope_paths=["other" if changed else "src"])
    if changed:
        assert not calls and saved[0]["sent_to"] == "unsent"
    else:
        assert len(calls) == 1 and calls[0].codex_session_id is None, saved[-1]["content"]
        assert calls[0].route("続き")["lens"] == "impact"
        assert "出力" in calls[0].history[-1]["content"]


def test_original_access_change_blocks_even_with_same_slot(interrupted, monkeypatch):
    rules = {"demo": [{"path": "src/demo.cbl", "kind": "exclude", "outside_scope": False}]}
    monkeypatch.setattr(store, "get_system_settings", lambda: {path_rules.SETTINGS_KEY: rules})
    assert _turn()["stop_headline"]

    def unavailable():
        raise OSError

    monkeypatch.setattr(store, "get_system_settings", unavailable)
    assert _turn()["stop_headline"]


def test_later_history_does_not_reintroduce_interrupted_answer(interrupted):
    interrupted.rows.extend([{"id": 3, "role": "user", "content": "別件", "sent_to": "openai"},
                             {"id": 4, "role": "assistant", "content": "回答"}])
    assert [row["content"] for row in chat_history._history_pairs(5, "openai")] == ["別件", "回答"]


@pytest.mark.parametrize("change", [
    None, "role", "changed", "slot", "permission", "target", "layer", "scope", "personal",
    "model", "restarted", "shared", "no_read", "no_record", "no_plan", "personal_previous",
])
def test_successful_turn_positions(interrupted, monkeypatch, change):
    from sherpa import research_followup as followup

    prev = interrupted
    prev.rows[-1].update(timed_out=False, completion="complete")
    ctx = SimpleNamespace(uid="demo", conversation_id=5, scope_meta=_SCOPE, personal=False,
                          history=chat_history._history_pairs(5, "openai"), world="demo")
    provider = CodexProvider(model="gpt-6.3-astra", system_settings={})
    st = prev.st
    st._started_ns = time.time_ns() + 2_000_000_000
    st.resume_sid = "session"
    if change == "no_read":
        st.call_log.rows.clear()
    if change == "no_plan":
        st._plan_final = None
    saved = {"extras": {"_read_positions": followup.capture(ctx, st)}}
    followup.remember(saved, "demo", 5, "openai", _SCOPE, provider, change != "personal_previous")
    assert "_read_positions" not in saved["extras"]
    record = {"conversation_id": 5, "detail": saved["extras"], "truncated": False}
    monkeypatch.setattr(investigation_records, "get_investigation_record",
                        lambda mid: record if mid == 2 and change != "no_record" else None)
    if change == "role":
        prev.user["role"] = "admin"
    elif change == "changed":
        prev.doc.write_text("edited")
    elif change == "slot":
        prev.slot["id"] = "other"
    elif change == "permission":
        prev.user["status"] = "disabled"
    elif change == "target":
        ctx.history = chat_history._history_pairs(5, "azure")
    elif change == "layer":
        st._layer = "docs"
    elif change == "scope":
        ctx.scope_meta = dict(_SCOPE, scope_paths=["other"])
    elif change == "personal":
        ctx.personal = True
    elif change == "model":
        provider.model = "gpt-6.4"
    elif change == "restarted":
        st.resume_sid = None
    elif change == "shared":
        monkeypatch.setattr(store, "list_shares_for_conversation", lambda *_: [1])
    result = followup.hint(ctx, st, provider)
    if change is None:
        assert '"src/demo.cbl":[[1,1]]' in result
        assert "途中" not in result and "sample" not in result
    else:
        assert not result


def test_followup_uses_only_ledger_lines_and_rejects_inflight_edit(interrupted):
    from sherpa import research_followup as followup

    st = interrupted.st
    ctx = SimpleNamespace(world="demo", personal=False)
    interrupted.doc.write_text("line\n" * 220)
    st._started_ns = time.time_ns() + 2_000_000_000
    st._plan_final = plan_ledger.parse_plan(_PLAN.replace("demo.cbl:1", "demo.cbl:205"))
    for start in (40, 80, 200):
        st.call_log.rows.append(_record("read_doc", {"doc_id": "src/demo.cbl", "start_line": start},
                                        {"doc_id": "src/demo.cbl", "start_line": start,
                                         "end_line": start + 10, "text": "line\n" * 11}))
    assert followup.capture(ctx, st)[0][1] == [(205, 205)]
    st._started_ns = time.time_ns()
    interrupted.doc.write_text("new")
    assert followup.capture(ctx, st) == []


def test_followup_rejects_folder_replaced_during_turn(interrupted):
    from sherpa import research_followup as followup

    old = interrupted.doc.parent
    new = old.with_name("other")
    new.mkdir()
    (new / interrupted.doc.name).write_text("different")
    interrupted.st._started_ns = time.time_ns()
    old.rename(old.with_name("previous"))
    new.rename(old)
    ctx = SimpleNamespace(world="demo", personal=False)
    assert followup.capture(ctx, interrupted.st) == []


def test_followup_rejects_rounded_filesystem_timestamps(interrupted):
    from sherpa import research_followup as followup

    ctx = SimpleNamespace(world="demo", personal=False)
    doc = interrupted.doc
    newest = max(p.stat().st_ctime_ns for p in (doc, doc.parent, doc.parent.parent))
    interrupted.st._started_ns = newest + 2_000_000
    assert followup.capture(ctx, interrupted.st) == []
    interrupted.st._started_ns = newest + 2_000_000_000
    assert followup.capture(ctx, interrupted.st)
