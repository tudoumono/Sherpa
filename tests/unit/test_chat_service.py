"""chat_service の回答・確認カードの保存、個人由来の引き継ぎと履歴の持ち越し。"""
from __future__ import annotations

import pytest

from sherpa import chat_history, scope_sel, store
from sherpa import chat_service as CS
from sherpa import exec_event as EE


def _try_init():
    try:
        store.init_schema()
    except Exception as e:
        pytest.skip(f"DB down: {e}")


def _new_conv():
    _try_init()
    return store.create_conversation(user_id="admin", world="v1", title="history test")["id"]


_NODE = {"type": "node", "id": "understand", "kind": "think", "label": "質問を理解",
         "detail": "内容を把握しました", "status": "done"}


# ---- 保存サイト（stream_message の answer・clarify） ----

class _FakeExecEventProvider:
    def __init__(self, events):
        self._events = events

    def run(self, ctx):
        return iter(self._events)


def _fixed_result(headline):
    return {"type": "_result",
            "env": {"headline": headline, "summary": {}, "data": {}, "sources": [],
                    "scope": {"world": "v1", "scope_paths": [], "source": "all"}},
            "decision": {"lens": "qa", "input": "q", "reason": "t"}}


def _fixed_result_with_investigation(headline, investigation_record):
    """provider が `_result` の別項目として渡す `investigation_record`（None＝台帳ゲートが走らなかった）付き。"""
    env = {"headline": headline, "summary": {}, "data": {}, "sources": [],
           "scope": {"world": "v1", "scope_paths": [], "source": "all"}}
    if investigation_record is not None:
        env["investigation"] = {"complete": investigation_record["complete"], "counts": {}}
    return {"type": "_result", "env": env, "decision": {"lens": "qa", "input": "q", "reason": "t"},
            "investigation_record": investigation_record}


def _fixed_question():
    return {"type": "question", "interaction_id": "q1", "mode": "single",
            "prompt": "確認したいことがあります。",
            "options": [{"id": "yes", "label": "はい", "description": ""},
                        {"id": "no", "label": "いいえ", "description": ""}],
            "allow_free_text": False}


def _mock_store_no_db(monkeypatch):
    """`store.*` を DB 不要のフェイクへ差し替える。戻り値は `add_message` に渡された行（挿入順）。"""
    saved: list = []
    counter = [0]

    def fake_add_message(conversation_id, role, content="", lens=None, route=None, trace=None,
                         answer=None, personal=False, sent_to=None, drop_session=False):
        counter[0] += 1
        row = {"id": counter[0], "conversation_id": conversation_id, "role": role, "content": content,
               "lens": lens, "route": route, "trace": trace, "answer": answer, "personal": personal, "sent_to": sent_to}
        saved.append(row)
        return row

    def fake_set_message_personal(message_id):
        for row in saved:
            if row["id"] == message_id:
                row["personal"] = True

    monkeypatch.setattr(store, "add_message", fake_add_message)
    monkeypatch.setattr(store, "recent_messages", lambda conversation_id, limit: [])
    monkeypatch.setattr(store, "get_session", lambda conversation_id: (None, None))
    monkeypatch.setattr(store, "get_codex_usage_total", lambda conversation_id: None)
    monkeypatch.setattr(store, "get_settings", lambda user_id: {})
    monkeypatch.setattr(store, "_read_system_settings_fresh", lambda **kw: {})   # get_provider と共有する唯一の読取点
    monkeypatch.setattr(store, "set_contains_personal_workspace", lambda *a, **k: None)
    monkeypatch.setattr(store, "set_message_personal", fake_set_message_personal)
    monkeypatch.setattr(store, "set_session_id", lambda *a, **k: None)
    monkeypatch.setattr(store, "audit", lambda *a, **k: None)
    monkeypatch.setattr(store, "conversation_is_personal_tainted", lambda conversation_id: False)
    monkeypatch.setattr(CS, "_known_terms", lambda session, world: [])   # グラフ・接続の確認をしない
    monkeypatch.setattr(CS.agentic_search, "tool_availability", lambda *a, **k: {"grep": True, "fulltext": True, "graph": True})
    return saved


def _use(monkeypatch, events):
    monkeypatch.setattr(CS, "get_provider", lambda settings, **kw: _FakeExecEventProvider(events))


def _turn(message="質問", session=None, **kw):
    """stream_message を最後まで回し、配信イベント列を返す。"""
    kw = {"world": "v1", "conversation_id": 999, "user_id": "admin", "scope_paths": scope_sel.ALL, **kw}
    return list(CS.stream_message(session, message, **kw))


def _answer_message(events):
    """配信イベント列から保存済み assistant メッセージ（answer イベントの message）を取り出す。"""
    return next(e for e in events if e.get("type") == "answer")["message"]


def _audits(monkeypatch) -> list:
    audits: list = []
    monkeypatch.setattr(store, "audit", lambda uid, action, *a, detail=None, **kw: audits.append(detail))
    return audits


def _rows(saved, role):
    return [r for r in saved if r["role"] == role]


def _stoppable_provider(stop_event, env):
    class _P:
        def run(self, ctx):
            yield dict(_NODE)
            stop_event.set()
            yield {"type": "_result", "env": env, "decision": {"lens": "qa", "input": "q", "reason": "t"}}
    return _P()


@pytest.mark.parametrize("site", ["answer", "clarify"])
def test_mock_store_saves_trace_version_2(monkeypatch, site):
    """trace_version は常に 2（保存サイト共通）。"""
    saved = _mock_store_no_db(monkeypatch)
    _use(monkeypatch, [_NODE, _fixed_question() if site == "clarify" else _fixed_result("mock 回答")])
    _turn()
    if site == "clarify":
        assert saved[-1]["lens"] == "clarify"
    else:
        assert saved[-1]["role"] == "assistant"
        assert [n["id"] for n in saved[-1]["trace"]] == ["understand"]
    assert saved[-1]["answer"]["trace_version"] == 2


def test_stream_message_saves_investigation_record_when_present(monkeypatch):
    """台帳は assistant message 保存の直後にその message id で保存を試みる（complete/incomplete の両方）。
    台帳の中身（manifest/items/coverage）は `messages.answer`／`messages.trace` に一切現れない。"""
    saved_records: list = []
    monkeypatch.setattr(CS.store_investigation, "save_investigation_record",
                        lambda message_id, conversation_id, **kw: saved_records.append(
                            {"message_id": message_id, "conversation_id": conversation_id, **kw}))
    for complete in (True, False):
        investigation_record = {"complete": complete,
                                "manifest": {"question_kind": "qa", "created_at": "t", "items": ["i1"]},
                                "items": {"i1": {"id": "i1", "subject": "本文っぽい何か"}},
                                "coverage": {"i1": ["hit"]}}
        _use(monkeypatch, [_fixed_result_with_investigation(f"回答(complete={complete})", investigation_record)])
        saved = _mock_store_no_db(monkeypatch)
        msg = _answer_message(_turn("台帳つきテスト"))
        assert msg["answer"]["investigation"]["recorded"] is True
        assert "manifest" not in msg["answer"]["investigation"]
        assert "本文っぽい何か" not in str(msg["answer"])
        for node in (msg["trace"] or []):
            assert "manifest" not in node and "items" not in node
        assert saved[-1] is msg
    assert [r["complete"] for r in saved_records] == [True, False]
    assert all(r["conversation_id"] == 999 and r["manifest"]["question_kind"] == "qa" for r in saved_records)
    assert all(r["items"]["i1"]["subject"] == "本文っぽい何か" for r in saved_records)


def test_stream_message_skips_investigation_save_when_no_ledger(monkeypatch):
    _mock_store_no_db(monkeypatch)
    save_calls: list = []
    monkeypatch.setattr(CS.store_investigation, "save_investigation_record",
                        lambda *a, **k: save_calls.append((a, k)))
    _use(monkeypatch, [_fixed_result("台帳なし回答")])
    msg = _answer_message(_turn("台帳なしテスト"))
    assert "investigation" not in msg["answer"] and save_calls == []


# ---- 個人由来の引き継ぎ ----

@pytest.mark.parametrize("tainted", [True, False])
def test_turn_inherits_conversation_personal_taint(monkeypatch, tainted):
    """会話が既に個人由来なら personal=False のターンの user/assistant 行も personal=True で保存する。"""
    saved = _mock_store_no_db(monkeypatch)
    monkeypatch.setattr(store, "conversation_is_personal_tainted", lambda conversation_id: tainted)
    _use(monkeypatch, [_fixed_result("回答")])
    _turn("2ターン目の質問", personal=False)
    assert _rows(saved, "user")[0]["personal"] is tainted
    assert _rows(saved, "assistant")[0]["personal"] is tainted


@pytest.mark.parametrize("wrote_files,expected", [(["一覧.md"], True), (None, False), (True, True)])
def test_turn_marks_personal_when_env_has_wrote_files(monkeypatch, wrote_files, expected):
    """書込みを発生させたターン（`env["wrote_files"]`）は個人由来（作成物カードの有無では判定しない）。"""
    saved = _mock_store_no_db(monkeypatch)
    env = {"headline": "一覧.md を作成しました。", "summary": {}, "data": {}, "sources": [],
           "scope": {"world": "v1", "scope_paths": [], "source": "all"}}
    if wrote_files:
        env["wrote_files"] = wrote_files
    if isinstance(wrote_files, list):
        env["created_files"] = [{"name": "一覧.md", "download_url": "/workspace/files/1/download"}]
    _use(monkeypatch, [{"type": "_result", "env": env, "decision": {"lens": "author", "input": "q", "reason": "t"}}])
    _turn("消費税率の一覧をExcelにまとめて", personal=False)
    assert _rows(saved, "user")[0]["personal"] is expected
    assert _rows(saved, "assistant")[0]["personal"] is expected


def test_stream_message_saves_clarify_card(monkeypatch):
    saved = _mock_store_no_db(monkeypatch)
    _use(monkeypatch, [_fixed_question()])
    events = _turn("確認が要る質問")
    assert next(e for e in events if e.get("type") == "question")["conversation_id"] == 999
    assert saved[-1]["role"] == "assistant" and saved[-1]["lens"] == "clarify"
    assert saved[-1]["answer"]["question"]["interaction_id"] == "q1"


def test_stream_message_clarify_inherits_conversation_personal_taint(monkeypatch):
    saved = _mock_store_no_db(monkeypatch)
    monkeypatch.setattr(store, "conversation_is_personal_tainted", lambda conversation_id: True)
    marked: list = []
    monkeypatch.setattr(store, "set_message_personal", lambda mid: marked.append(mid))
    _use(monkeypatch, [_fixed_question()])
    _turn("確認が要る質問", personal=False)
    assert saved[-1]["lens"] == "clarify" and saved[-1].get("personal") is True
    assert marked


def test_stream_message_personal_check_failure_falls_closed(monkeypatch):
    saved = _mock_store_no_db(monkeypatch)

    def _boom(conversation_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(store, "conversation_is_personal_tainted", _boom)
    _use(monkeypatch, [_fixed_result("回答")])
    _turn(personal=False)
    assert saved[-1]["role"] == "assistant" and saved[-1].get("personal") is True


# ---- stream_message end-to-end（要 Postgres・DB down は skip） ----

def test_stream_message_saves_trace_version_and_hierarchy(monkeypatch):
    conv_id = _new_conv()
    parent = EE.build_event("agent-1", "agent", "サブ開始", "worker1 を起動", "done",
                            event_type="agent_started", agent_run_id="sub:worker1:1",
                            parent_agent_run_id="main", run_id="run-abc")
    child = EE.build_event("tool-1", "tool", "資料を検索", "「消費税」", "done",
                           event_type="tool_started", parent_id="agent-1",
                           agent_run_id="sub:worker1:1", run_id="run-abc", phase="gather", seq=1)
    _use(monkeypatch, [parent, child, _fixed_result("v2 テスト回答")])
    msg = _answer_message(list(CS.stream_message(None, "EXT-1 flag on テスト", world="v1", conversation_id=conv_id,
                                                 user_id="admin", scope_paths=scope_sel.ALL)))
    assert msg["answer"]["trace_version"] == 2
    by_id = {n["id"]: n for n in msg["trace"]}
    assert by_id["agent-1"]["agent_run_id"] == "sub:worker1:1"
    assert by_id["agent-1"]["event_type"] == "agent_started"
    assert by_id["tool-1"]["parent_id"] == "agent-1" and by_id["tool-1"]["agent_run_id"] == "sub:worker1:1"
    assert by_id["tool-1"]["phase"] == "gather"


# ---- 履歴 priming（`_clip_history_msg` 純関数・`_history_pairs` は要 Postgres） ----

def test_clip_history_msg():
    assert CS._clip_history_msg("短い文") == "短い文"
    assert CS._clip_history_msg("") == "" and CS._clip_history_msg(None) == ""
    out = CS._clip_history_msg("あ" * (CS._HISTORY_MSG_CHARS + 50))
    assert out.startswith("あ" * 10) and out.endswith("…（省略）")
    assert len(out) == CS._HISTORY_MSG_CHARS + len("…（省略）")


def _add_pairs(cid, *pairs):
    for q, a in pairs:
        store.add_message(cid, "user", q)
        if a is not None:
            store.add_message(cid, "assistant", a)


def _pair_msgs(*pairs):
    return [m for q, a in pairs for m in ({"role": "user", "content": q}, {"role": "assistant", "content": a})]


def test_history_pairs_none_conversation_id_returns_empty():
    assert CS._history_pairs(None) == []


def test_history_pairs_only_complete_pairs_in_chronological_order():
    cid = _new_conv()
    _add_pairs(cid, ("質問1", "回答1"), ("質問2", "回答2"))
    assert CS._history_pairs(cid) == _pair_msgs(("質問1", "回答1"), ("質問2", "回答2"))


def test_history_pairs_drops_unpaired_user_row_from_stopped_turn():
    """途中停止で assistant 未保存のまま残る不対 user 行は履歴から落ちる（交互制約に対して安全）。"""
    cid = _new_conv()
    _add_pairs(cid, ("質問1", "回答1"), ("止められた質問", None), ("質問2", "回答2"))
    hist = CS._history_pairs(cid)
    assert hist == _pair_msgs(("質問1", "回答1"), ("質問2", "回答2"))
    assert "止められた質問" not in [m["content"] for m in hist]


def test_history_pairs_caps_to_recent_n_pairs():
    cid = _new_conv()
    n = CS._HISTORY_TURNS + 2
    _add_pairs(cid, *[(f"質問{i}", f"回答{i}") for i in range(n)])
    hist = CS._history_pairs(cid)
    assert len(hist) == CS._HISTORY_TURNS * 2
    assert [m["content"] for m in hist if m["role"] == "user"] == [f"質問{i}" for i in range(n - CS._HISTORY_TURNS, n)]


def test_history_pairs_respects_char_budget_dropping_oldest_pairs_first():
    cid = _new_conv()
    big = "x" * 1000
    _add_pairs(cid, *[(f"{big}-u{i}", f"{big}-a{i}") for i in range(5)])
    hist = CS._history_pairs(cid)
    assert sum(len(m["content"]) for m in hist) <= CS._HISTORY_CHAR_BUDGET
    kept_users = [m["content"] for m in hist if m["role"] == "user"]
    assert kept_users[-1] == f"{big}-u4" and f"{big}-u0" not in kept_users


def test_history_pairs_clips_individual_message_over_char_limit():
    cid = _new_conv()
    _add_pairs(cid, ("質問1", "あ" * (CS._HISTORY_MSG_CHARS + 100)))
    a = next(m for m in CS._history_pairs(cid) if m["role"] == "assistant")
    assert len(a["content"]) == CS._HISTORY_MSG_CHARS + len("…（省略）") and a["content"].endswith("…（省略）")


def test_history_pairs_raises_on_read_failure(monkeypatch):
    monkeypatch.setattr(store, "recent_messages", lambda c, limit: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(chat_history.HistoryUnavailable):
        CS._history_pairs(123)


def test_history_pairs_survives_unpaired_row_pileup_pushing_window():
    """固定窓のまま不対行が積まれても古い完全対が押し出されない（段階的な窓拡大）。"""
    cid = _new_conv()
    n = CS._HISTORY_TURNS
    _add_pairs(cid, *[(f"質問{i}", f"回答{i}") for i in range(n)])
    _add_pairs(cid, *[(f"止められた質問{i}", None) for i in range(10)])
    kept_users = [m["content"] for m in CS._history_pairs(cid) if m["role"] == "user"]
    assert kept_users == [f"質問{i}" for i in range(n)]


def test_history_pairs_zero_turns_disables_priming(monkeypatch):
    cid = _new_conv()
    _add_pairs(cid, ("質問1", "回答1"))
    monkeypatch.setattr(chat_history, "_HISTORY_TURNS", 0)
    assert CS._history_pairs(cid) == []


def test_history_pairs_window_expansion_capped_at_512_rows(monkeypatch):
    calls = []

    def _fake_recent_messages(conversation_id, limit):
        calls.append(limit)
        return [{"id": i, "role": "user", "content": f"u{i}"} for i in range(limit)]   # 常に不対な user 行

    monkeypatch.setattr(store, "recent_messages", _fake_recent_messages)
    assert CS._history_pairs(999) == []
    assert calls[-1] == 512 and calls == sorted(calls)


def test_history_note_does_not_claim_drop_when_window_only_filled_by_unpaired_rows():
    cid = _new_conv()
    n = CS._HISTORY_TURNS
    _add_pairs(cid, *[(f"質問{i}", f"回答{i}") for i in range(n)])
    _add_pairs(cid, *[(f"止められた質問{i}", None) for i in range(8)])
    note = CS._history_pairs(cid).note
    assert "対は" not in note
