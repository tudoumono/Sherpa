"""外部への送信の確認（承認まで送らない）と、接続先をまたぐ会話（前のやり取り・セッションを外部へ渡さない）の試験。
送る所（Codex の起動 `CodexProvider.run`）を偽物に替え、要求の回数・送り先・添えた履歴・開いたセッションを見る。
DB は会話の行を持つ偽物に替える。
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import pytest

from sherpa import agent_constructs, chat_history, scope_sel, send_target, store
from sherpa import chat_service as CS
from sherpa import codex_jobs_worker as JW
from sherpa.external_send_review import HELD_MESSAGE
from sherpa.providers import _UnwiredProvider
from sherpa.providers.codex import sandbox as SB
from sherpa.providers.codex.provider import CodexProvider
from sherpa.store import external_send as es

OLLAMA_URL = "http://127.0.0.1:11434"
AZURE = {"openai_endpoint_kind": "azure", "openai_base_url": "https://example-res.openai.azure.com"}
ONPREM = {"openai_endpoint_kind": "custom", "openai_base_url": "https://10.0.0.5/v1"}
OPENAI = {"openai_endpoint_kind": "openai"}


class _Conv:
    """会話 1 つ分の偽の DB（質問と回答の行・セッションの番号と印）。"""

    def __init__(self, user_settings, sys_settings):
        self.rows: list[dict] = []
        self.session: tuple = (None, None)
        self.user_settings, self.sys_settings = user_settings, sys_settings

    def pair(self, sent_to=None, answered_by=None, q="前の質問", a="前の回答"):
        self.add("user", q, sent_to=sent_to)
        answer = {"activity": {"settings": {"config": answered_by}}} if answered_by else {"headline": a}
        self.add("assistant", a, answer=answer)

    def add(self, role, content="", lens=None, route=None, trace=None, answer=None, personal=False,
            sent_to=None, drop_session=False, conversation_id=None):
        row = {"id": len(self.rows) + 1, "role": role, "content": content, "answer": answer,
               "personal": personal, "sent_to": sent_to, "lens": lens, "route": route, "trace": trace}
        self.rows.append(row)
        if drop_session:
            self.session = (None, None)
        return dict(row)

    def recent(self, limit):
        return [{"id": r["id"], "role": r["role"], "content": r["content"], "sent_to": r["sent_to"],
                 "answered_by": _config(r["answer"])} for r in self.rows[-limit:]]

    def question_targets(self):
        out = []
        for i, r in enumerate(self.rows):
            if r["role"] == "user":
                nxt = self.rows[i + 1] if i + 1 < len(self.rows) else None
                out.append({"sent_to": r["sent_to"],
                            "answered_by": _config(nxt["answer"]) if nxt and nxt["role"] == "assistant" else None})
        return out

    def questions(self):
        return [r for r in self.rows if r["role"] == "user"]


def _config(answer):
    return (((answer or {}).get("activity") or {}).get("settings") or {}).get("config")


@pytest.fixture
def world(monkeypatch):
    """偽の DB と、送る所の偽物を用意する。`calls` に送った要求（送り先・履歴・セッション）が積まれる。"""
    state = {"conv": None, "calls": [], "ollama_down": False, "fail_send": False}

    def conv():
        return state["conv"]

    monkeypatch.setattr(store, "add_message", lambda cid, role, content="", **kw: conv().add(role, content, **kw))
    monkeypatch.setattr(CS.store_investigation, "save_investigation_record", lambda *a, **kw: None)
    monkeypatch.setattr(store, "recent_messages", lambda cid, limit: conv().recent(limit))
    monkeypatch.setattr(store, "get_session", lambda cid: conv().session)
    monkeypatch.setattr(store, "question_targets", lambda cid: conv().question_targets())
    monkeypatch.setattr(store, "set_session_id",
                        lambda cid, sid, sent_to=None: setattr(conv(), "session", (sid, sent_to)))
    monkeypatch.setattr(store, "get_codex_usage_total", lambda cid: {"total_tokens": 5})
    monkeypatch.setattr(store, "get_settings", lambda uid: dict(conv().user_settings))
    monkeypatch.setattr(store, "_read_system_settings_fresh", lambda **kw: dict(conv().sys_settings))
    for name in ("set_contains_personal_workspace", "set_message_personal", "audit"):
        monkeypatch.setattr(store, name, lambda *a, **k: None)
    monkeypatch.setattr(store, "conversation_is_personal_tainted", lambda cid: False)
    monkeypatch.setattr(CS, "_known_terms", lambda session, world: [])
    monkeypatch.setattr(CS.agentic_search, "tool_availability", lambda *a, **k: {"grep": True})

    def fake_get_provider(settings, system_settings=None):
        try:
            agent_constructs.effective_agent(settings, system_settings=system_settings, strict=True)
        except agent_constructs.InvalidAgentConfigError as e:
            return _UnwiredProvider("AI の選択", str(e))
        choice = agent_constructs.codex_model_provider(settings, system_settings=system_settings)
        return CodexProvider(None, "m", False, OLLAMA_URL if choice == "ollama" else None,
                             system_settings=system_settings)

    monkeypatch.setattr(CS, "get_provider", fake_get_provider)

    def fake_run(self, ctx):
        where = "ollama" if self._ollama_base_url else (self._system_settings or {}).get("openai_endpoint_kind", "openai")
        state["calls"].append({"to": where, "base": (self._system_settings or {}).get("openai_base_url"),
                               "history": [h["content"] for h in (ctx.history or [])],
                               "session": ctx.codex_session_id, "usage_prev": ctx.codex_usage_prev_total,
                               "message": ctx.message})
        if (where == "ollama" and state["ollama_down"]) or state["fail_send"]:
            raise ConnectionError("送る前に失敗")
        env = {"lens": "qa", "headline": "答え", "summary": {"total": 0}, "data": {}, "sources": [],
               "scope": {"world": ctx.world, "scope_paths": [], "source": "all"},
               "codex_session_id": f"sid-{len(state['calls'])}", "activity": {"settings": {"config": where}}}
        yield {"type": "_result", "env": env, "decision": {"lens": "qa", "input": ctx.message, "reason": "t"}}

    monkeypatch.setattr(CodexProvider, "run", fake_run)
    return state


def _ask(state, message="次の質問", *, personal_only=False, stop=False):
    scope = [] if personal_only else scope_sel.ALL
    stop_event = threading.Event()
    if stop:
        stop_event.set()
    events = list(CS.stream_message(None, message, world="v1", conversation_id=1, user_id="u1",
                                    scope_paths=scope, personal=personal_only, stop_event=stop_event))
    return next((e["message"] for e in events if e.get("type") == "answer"), None)


def _review(state, routes=es.ROUTES):
    return {"state": state, "routes": list(routes), "facts_applied": False}


def _sys(endpoint, review=None, default="openai", **extra):
    s = {**endpoint, "codex_default_model_provider": default, **extra}
    if review is not None:
        s[es.KEY] = review
    return s


# ===== T11 承認まで送らない =====

UNSELECTED = {"agent": "", "codex_model_provider": ""}
OWN_CODEX = {"agent": "codex", "codex_model_provider": "openai"}
SIMPLE = {"agent": "simple", "codex_model_provider": ""}


@pytest.mark.parametrize("review_state", [es.PENDING, "broken", "unknown_route"])
@pytest.mark.parametrize("user,personal_only", [(UNSELECTED, False), (UNSELECTED, True), (OWN_CODEX, True)],
                         ids=["X2-shared", "X2-personal", "X3-own-codex"])
def test_pending_holds_external_question_without_any_request(world, review_state, user, personal_only):
    broken = {"broken": {"state": "?", "routes": "x"}, "unknown_route": {"state": es.PENDING, "routes": ["unknown"]}}
    review = broken.get(review_state) or _review(review_state)
    world["conv"] = _Conv(user, _sys(AZURE, review))
    msg = _ask(world, personal_only=personal_only)
    assert world["calls"] == []
    assert msg["content"] == HELD_MESSAGE and msg["answer"]["completion"] == "failed"
    assert world["conv"].questions()[-1]["sent_to"] == send_target.UNSENT


def test_simple_user_waits_for_admin_while_pending_instead_of_being_told_to_choose(world):
    """承認待ちの間に AI の選び直しを案内すると、確認を飛ばして外部へ送れてしまう。"""
    world["conv"] = _Conv(SIMPLE, _sys(AZURE, _review(es.PENDING)))
    msg = _ask(world)
    assert world["calls"] == [] and msg["content"] == HELD_MESSAGE


@pytest.mark.parametrize("review_state", [es.LOCAL, es.APPROVED, None])
def test_simple_user_is_told_to_choose_again_and_nothing_is_sent(world, review_state):
    world["conv"] = _Conv(SIMPLE, _sys(AZURE, _review(review_state) if review_state else None))
    msg = _ask(world)
    assert world["calls"] == [] and "選び直して" in msg["content"]


@pytest.mark.parametrize("review_state", [es.PENDING, es.LOCAL, es.APPROVED, None])
def test_own_codex_shared_question_always_goes_to_its_endpoint(world, review_state):
    world["conv"] = _Conv(OWN_CODEX, _sys(AZURE, _review(review_state) if review_state else None))
    _ask(world)
    assert [c["to"] for c in world["calls"]] == ["azure"]


@pytest.mark.parametrize("review_state", [es.PENDING, es.LOCAL, es.APPROVED])
@pytest.mark.parametrize("user,personal_only", [(UNSELECTED, False), (UNSELECTED, True), (OWN_CODEX, True)])
def test_internal_target_is_never_held(world, review_state, user, personal_only):
    world["conv"] = _Conv({**user, "codex_model_provider": "ollama" if user is OWN_CODEX else ""},
                          _sys(AZURE, _review(review_state), default="ollama"))
    _ask(world, personal_only=personal_only)
    assert [c["to"] for c in world["calls"]] == ["ollama"]


@pytest.mark.parametrize("user,personal_only", [(UNSELECTED, False), (UNSELECTED, True), (OWN_CODEX, True)])
def test_keep_local_sends_only_to_ollama_and_approved_sends_external(world, user, personal_only):
    world["conv"] = _Conv(user, _sys(AZURE, _review(es.LOCAL)))
    _ask(world, personal_only=personal_only)
    assert [c["to"] for c in world["calls"]] == ["ollama"]
    assert world["conv"].questions()[-1]["sent_to"] == send_target.OLLAMA
    world["conv"].sys_settings = _sys(AZURE, _review(es.APPROVED))
    _ask(world, personal_only=personal_only)
    assert [c["to"] for c in world["calls"]] == ["ollama", "azure"]


def test_route_removed_from_review_is_not_held(world):
    world["conv"] = _Conv(UNSELECTED, _sys(AZURE, _review(es.PENDING, routes=[es.ROUTE_JOBS])))
    _ask(world)
    assert [c["to"] for c in world["calls"]] == ["azure"]


def test_keep_local_does_not_continue_external_session_and_ollama_down_never_falls_back(world):
    conv = _Conv(UNSELECTED, _sys(AZURE, _review(es.LOCAL)))
    conv.pair(sent_to="azure")
    conv.session = ("sid-azure", "azure")
    world["conv"] = conv
    _ask(world)
    assert world["calls"][-1]["to"] == "ollama" and world["calls"][-1]["session"] is None
    world["ollama_down"] = True
    with pytest.raises(ConnectionError):
        _ask(world)
    assert [c["to"] for c in world["calls"]] == ["ollama", "ollama"]


def test_no_review_setting_changes_nothing(world):
    conv = _Conv(UNSELECTED, _sys(AZURE))
    conv.pair(sent_to="azure", q="q1", a="a1")
    conv.session = ("sid-1", "azure")
    world["conv"] = conv
    msg = _ask(world)
    call = world["calls"][-1]
    assert call["to"] == "azure" and call["session"] == "sid-1" and call["history"] == ["q1", "a1"]
    assert call["usage_prev"] == {"total_tokens": 5}
    assert not msg["answer"].get("notices")
    assert conv.session == ("sid-1", "azure")


# ===== T11 外部連携の仕事 =====

def _job_sys(review, default="openai"):
    return {**AZURE, "codex_default_model_provider": default, **({es.KEY: review} if review else {})}


@pytest.mark.parametrize("review", [_review(es.PENDING), {"state": 1}, None, _review(es.LOCAL), _review(es.APPROVED)],
                         ids=["pending", "broken", "none", "local", "approved"])
def test_job_settings_follow_review(review):
    sys_s = _job_sys(review)
    if review is not None and review.get("state") not in (es.LOCAL, es.APPROVED):
        with pytest.raises(JW.ExternalSendHeld):
            JW._codex_settings(sys_s)
        return
    s = JW._codex_settings(sys_s)
    expected = "ollama" if review and review["state"] == es.LOCAL else "openai"
    assert agent_constructs.codex_model_provider(s, system_settings=sys_s) == expected


def test_job_with_internal_target_is_not_held():
    s = JW._codex_settings(_job_sys(_review(es.PENDING), default="ollama"))
    assert s["agent"] == "codex"


def test_job_acceptance_is_refused_while_held(monkeypatch):
    monkeypatch.setattr(JW, "_answer_worker_alive", lambda: True)
    monkeypatch.setattr(store, "_read_system_settings_fresh", lambda **kw: _job_sys(_review(es.PENDING)))
    with pytest.raises(JW.CodexUnavailable):
        JW.check_available()


def test_accepted_job_fails_without_sending_while_held(monkeypatch):
    from types import SimpleNamespace
    failed, sent = [], []
    monkeypatch.setattr(JW.store_jobs, "key_principal", lambda _: {"owner_uid": None, "created_by": "admin"})
    monkeypatch.setattr(JW.worlds, "accessible_world_ids", lambda _: {"v1"})
    monkeypatch.setattr(JW.store_jobs, "get_job", lambda jid: {"status": "running"})
    monkeypatch.setattr(JW.store_jobs, "mark_failed", lambda jid, **kw: failed.append(kw))
    monkeypatch.setattr(JW, "_release_slot", lambda jid: None)
    monkeypatch.setattr(JW.worlds, "resolve_external_world", lambda w: SimpleNamespace(status="ok", path=Path(".")))
    monkeypatch.setattr(JW.scope_mod, "valid_scope_paths", lambda *a, **k: True)
    monkeypatch.setattr(store, "_read_system_settings_fresh", lambda **kw: _job_sys(_review(es.PENDING)))
    monkeypatch.setattr(CodexProvider, "run", lambda self, ctx: sent.append(ctx) or iter(()))
    job = {"id": "j1", "world": "v1", "query": "q", "scope_paths": [], "scope_all": True, "depth": "standard"}
    JW._execute_job(job, threading.Event())
    assert sent == [] and failed == [{"error_code": "codex_failed"}]


# ===== T14 接続先をまたぐ会話 =====

def test_ollama_conversation_continued_on_azure_sends_no_history_and_no_session(world):
    conv = _Conv(UNSELECTED, _sys(AZURE))
    conv.pair(sent_to="ollama", q="社内の質問", a="社内の回答")
    conv.session = ("sid-ollama", "ollama")
    world["conv"] = conv
    msg = _ask(world)
    call = world["calls"][-1]
    assert call["to"] == "azure" and call["history"] == [] and call["session"] is None and call["usage_prev"] is None
    assert [n["kind"] for n in msg["answer"]["notices"]] == ["history_withheld"]
    assert conv.session == ("sid-1", "azure")
    assert [r["content"] for r in conv.rows[:2]] == ["社内の質問", "社内の回答"]   # 会話は消さない


def _kinds(msg):
    return [n["kind"] for n in msg["answer"].get("notices") or []]


def test_withheld_notice_appears_only_when_the_new_session_starts(world):
    conv = _Conv(UNSELECTED, _sys(AZURE))
    conv.pair(sent_to="ollama", q="社内の質問", a="社内の回答")
    conv.session = ("sid-ollama", "ollama")
    world["conv"] = conv
    assert _kinds(_ask(world)) == ["history_withheld"]
    second = _ask(world, "その次の質問")
    assert world["calls"][-1]["session"] == "sid-1" and "history_withheld" not in _kinds(second)


def test_question_stopped_before_sending_does_not_break_or_warn_in_azure_conversation(world):
    """範囲の選び忘れなどで送らずに止めた質問があっても、Azure だけの会話は続き、「別の AI」の注記も出ない。"""
    conv = _Conv(UNSELECTED, _sys(AZURE))
    conv.pair(answered_by="azure", q="q1", a="a1")
    conv.pair(sent_to=send_target.UNSENT, q="止めた質問", a="範囲を選んでください")
    conv.session = ("sid-old", None)
    world["conv"] = conv
    msg = _ask(world)
    call = world["calls"][-1]
    assert call["session"] == "sid-old" and call["history"] == ["q1", "a1"]
    assert "history_withheld" not in _kinds(msg)


def test_legacy_azure_only_conversation_keeps_history_and_session(world):
    conv = _Conv(UNSELECTED, _sys(AZURE))
    conv.pair(answered_by="azure", q="q1", a="a1")
    conv.pair(answered_by="azure", q="q2", a="a2")
    conv.session = ("sid-old", None)
    world["conv"] = conv
    _ask(world)
    call = world["calls"][-1]
    assert call["session"] == "sid-old" and call["history"] == ["q1", "a1", "q2", "a2"]


@pytest.mark.parametrize("legacy", [("azure", "ollama"), ("azure", None), ("azure", "custom")],
                         ids=["mixed", "missing-record", "compat"])
def test_legacy_conversation_with_unconfirmed_answer_starts_new_session_with_confirmed_pairs(world, legacy):
    conv = _Conv(UNSELECTED, _sys(AZURE))
    conv.pair(answered_by=legacy[0], q="q-azure", a="a-azure")
    conv.pair(answered_by=legacy[1], q="q-other", a="a-other")
    conv.session = ("sid-old", None)
    world["conv"] = conv
    _ask(world)
    call = world["calls"][-1]
    assert call["session"] is None and call["history"] == ["q-azure", "a-azure"]
    assert conv.questions()[-1]["sent_to"] == "azure"


@pytest.mark.parametrize("before,after,old_stamp", [
    (ONPREM, AZURE, None), (AZURE, OPENAI, "azure"),
], ids=["onprem-to-azure", "azure-to-openai"])
def test_switching_external_kind_withholds_previous_pairs(world, before, after, old_stamp):
    old = send_target.current(UNSELECTED, _sys(before))
    assert old == old_stamp or old.startswith("onprem:")
    conv = _Conv(UNSELECTED, _sys(after))
    conv.pair(sent_to=old)
    conv.session = ("sid-old", old)
    world["conv"] = conv
    _ask(world)
    call = world["calls"][-1]
    assert call["history"] == [] and call["session"] is None


def test_onprem_is_internal_and_receives_all_history(world):
    conv = _Conv(UNSELECTED, _sys(ONPREM))
    conv.pair(sent_to="azure", q="q1", a="a1")
    conv.pair(sent_to="ollama", q="q2", a="a2")
    world["conv"] = conv
    _ask(world)
    assert world["calls"][-1]["history"] == ["q1", "a1", "q2", "a2"]


def _ollama_conv_switched_to_azure(world, review=None):
    conv = _Conv(UNSELECTED, _sys(AZURE, review))
    conv.pair(sent_to="ollama")
    conv.session = ("sid-ollama", "ollama")
    world["conv"] = conv
    return conv


@pytest.mark.parametrize("first", ["held", "fails_before_send", "stopped"])
def test_next_question_never_opens_previous_session_after_first_external_question(world, first):
    conv = _ollama_conv_switched_to_azure(world, _review(es.PENDING) if first == "held" else None)
    if first == "fails_before_send":
        world["fail_send"] = True
        with pytest.raises(ConnectionError):
            _ask(world)
        world["fail_send"] = False
    else:
        _ask(world, stop=(first == "stopped"))
    assert conv.session[0] != "sid-ollama"
    conv.sys_settings = _sys(AZURE, _review(es.APPROVED) if first == "held" else None)
    before = len(world["calls"])
    _ask(world)
    assert world["calls"][-1]["to"] == "azure" and world["calls"][-1]["session"] is None
    assert len(world["calls"]) == before + 1


def test_same_external_conversation_keeps_history_and_session(world):
    conv = _Conv(UNSELECTED, _sys(AZURE))
    conv.pair(sent_to="azure", q="q1", a="a1")
    conv.session = ("sid-a", "azure")
    world["conv"] = conv
    _ask(world)
    _ask(world)
    calls = world["calls"]
    assert calls[0]["session"] == "sid-a" and calls[1]["session"] == "sid-1"
    assert calls[1]["history"] == ["q1", "a1", "次の質問", "答え"]


def test_forked_conversation_rows_without_records_are_not_sent_externally(world):
    conv = _Conv(UNSELECTED, _sys(AZURE))
    conv.pair(q="写した質問", a="写した回答")   # 共有から続けた会話の、印も記録も無い行
    conv.pair(sent_to="ollama")                # 写した印が社内の行
    world["conv"] = conv
    _ask(world)
    assert world["calls"][-1]["history"] == []


def test_history_pairs_internal_target_keeps_everything(monkeypatch):
    conv = _Conv({}, {})
    conv.pair(sent_to="azure")
    conv.pair(answered_by=None)
    monkeypatch.setattr(store, "recent_messages", lambda cid, limit: conv.recent(limit))
    got = chat_history._history_pairs(1, send_target.OLLAMA)
    assert len(got) == 4 and got.withheld == 0


def test_crash_before_question_saved_records_unsent(monkeypatch):
    from sherpa import chat_run
    conv = _Conv({}, {})
    monkeypatch.setattr(store, "add_message", lambda cid, role, content="", **kw: conv.add(role, content, **kw))
    monkeypatch.setattr(store, "audit", lambda *a, **k: None)
    chat_run._persist_turn_crash(1, "質問", "u1", "v1", False, RuntimeError("x"))
    assert conv.questions()[0]["sent_to"] == send_target.UNSENT


# ===== C3 Ollama の作業場所に Codex のログイン情報を置かない =====

def test_question_never_taken_by_a_worker_is_recorded_as_unsent(monkeypatch):
    from sherpa import chat_run_journal, store
    saved = []
    monkeypatch.setattr(store, "add_message", lambda cid, role, content, **kw: saved.append((role, content, kw)))
    chat_run_journal._save_question({"conversation_id": 1, "request": {"message": "取り出されなかった質問"}})
    assert [(role, content, kw["sent_to"]) for role, content, kw in saved] == [
        ("user", "取り出されなかった質問", send_target.UNSENT)]


def test_ollama_codex_home_has_no_auth_even_if_left_from_crashed_turn(tmp_path, monkeypatch):
    real = tmp_path / "real"
    real.mkdir()
    (real / "auth.json").write_text("{}")
    monkeypatch.setenv("CODEX_HOME", str(real))
    home = tmp_path / "conv-home"
    home.mkdir()
    (home / "auth.json").symlink_to(real / "auth.json")
    SB._prepare_codex_home(home, OLLAMA_URL, True)
    assert not (home / "auth.json").exists() and not (home / "auth.json").is_symlink()
    assert (real / "auth.json").exists()
    monkeypatch.setattr("sherpa.llm.assert_openai_io_allowed", lambda: None)
    SB._prepare_codex_home(home, None, True)
    assert (home / "auth.json").is_symlink()


def test_provider_whose_target_differs_from_recorded_target_is_not_run(world):
    world["conv"] = _Conv(UNSELECTED, _sys(AZURE))
    other = CodexProvider(None, "m", False, OLLAMA_URL, system_settings=_sys(AZURE))
    events = list(CS.stream_message(None, "q", world="v1", conversation_id=1, user_id="u1",
                                    scope_paths=scope_sel.ALL, provider=other))
    msg = next(e["message"] for e in events if e.get("type") == "answer")
    assert world["calls"] == [] and msg["content"] == CS.TARGET_MISMATCH_MESSAGE
    assert world["conv"].questions()[-1]["sent_to"] == send_target.UNSENT


@pytest.mark.parametrize("skipped", [False, True])
def test_migrated_simple_user_is_still_protected_after_revoke_when_unselected_was_excluded(world, skipped):
    review = _review(es.PENDING, [es.ROUTE_SIMPLE])
    review["simple_users"] = [{"user_id": "u1", "before": ["simple", ""], "set": ["", ""], "skipped": skipped}]
    world["conv"] = _Conv(UNSELECTED, _sys(AZURE, review))
    assert _ask(world)["content"] == HELD_MESSAGE and not world["calls"]
    world["conv"] = _Conv(UNSELECTED, _sys(AZURE, {**review, "simple_users": []}))
    _ask(world)
    assert [call["to"] for call in world["calls"]] == ["azure"]


def test_queued_question_reloads_decision_before_running(world, monkeypatch):
    from sherpa import chat_run

    pending = _review(es.PENDING, [es.ROUTE_PERSONAL_ONLY])
    world["conv"] = _Conv(OWN_CODEX, _sys(AZURE, pending))
    queued = chat_run.turn_request("確認", "v1", "u1", [], True, settings=OWN_CODEX,
                                   sys_settings=_sys(AZURE, _review(es.APPROVED)))
    assert es.KEY not in queued["sys_settings"]
    queued["sys_settings"][es.KEY] = _review(es.APPROVED)
    monkeypatch.setattr(store, "get_key_settings", lambda uid, fields: (
        {}, {es.KEY: pending} if es.KEY in fields else {}))
    events = []
    chat_run.run_fn_factory_from_request(queued)(1)(threading.Event(), events.append)
    assert not world["calls"]
    assert any(e.get("type") == "answer" and e["message"]["content"] == HELD_MESSAGE for e in events)
