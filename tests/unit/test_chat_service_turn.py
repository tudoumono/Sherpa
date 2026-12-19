"""1ターンの設定・所要時間・停止とイベント配信。"""
from __future__ import annotations

import threading

import pytest

from sherpa import chat_service as CS
from sherpa import scope_sel, store
from tests.unit.test_chat_service import (
    _NODE,
    _answer_message,
    _audits,
    _FakeExecEventProvider,
    _fixed_question,
    _fixed_result,
    _mock_store_no_db,
    _rows,
    _stoppable_provider,
    _turn,
    _use,
)

# ---- system_settings は 1 ターン 1 回の fresh read を共有する ----

def test_turn_shares_one_system_settings_snapshot_with_get_provider(monkeypatch):
    _mock_store_no_db(monkeypatch)
    sentinel = {"depth_base_grep_max_hits": 42}
    monkeypatch.setattr(store, "_read_system_settings_fresh", lambda **kw: sentinel)
    captured = {}

    def fake_get_provider(settings, system_settings=None):
        captured["system_settings"] = system_settings
        return _FakeExecEventProvider([_fixed_result("mock 回答")])

    monkeypatch.setattr(CS, "get_provider", fake_get_provider)
    _turn()
    assert captured["system_settings"] is sentinel


def test_turn_fails_closed_when_system_settings_read_fails(monkeypatch):
    _mock_store_no_db(monkeypatch)

    def _boom(**kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(store, "_read_system_settings_fresh", _boom)
    _use(monkeypatch, [_fixed_result("x")])
    with pytest.raises(RuntimeError):
        _turn()


@pytest.mark.parametrize("stored,requested", [(True, False), (False, True), (False, False), (True, True)])
def test_turn_web_search_param_overrides_stored_codex_web_search(monkeypatch, stored, requested):
    """実行に使う codex_web_search はチャットごとの引数のみ（保存済み個人設定は無視）。"""
    _mock_store_no_db(monkeypatch)
    monkeypatch.setattr(store, "get_settings", lambda user_id: {"codex_web_search": stored})
    captured = {}

    def _fake_get_provider(settings, **kw):
        captured["settings"] = settings
        return _FakeExecEventProvider([_fixed_result("mock 回答")])

    monkeypatch.setattr(CS, "get_provider", _fake_get_provider)
    _turn(web_search=requested)
    assert captured["settings"]["codex_web_search"] is requested


# ---- 1 ターンの所要時間（answer.duration_ms）・停止 ----

@pytest.mark.parametrize("events,t0,t1,expected", [
    ([_fixed_result("mock stream 回答")], 200.0, 200.5, 500),
    ([_fixed_question()], 300.0, 300.1, 100),
], ids=["answer", "clarify"])
def test_turn_saves_duration_ms(monkeypatch, events, t0, t1, expected):
    saved = _mock_store_no_db(monkeypatch)
    it = iter((t0, t1))
    monkeypatch.setattr(CS.time, "monotonic", lambda: next(it))
    _use(monkeypatch, events)
    _turn()
    assert saved[-1]["role"] == "assistant" and saved[-1]["answer"]["duration_ms"] == expected


def _stopped_terminal_result(headline="1巡目で打ち切りました（利用者の操作で停止したため）。"):
    ev = _fixed_result(headline)
    ev["env"]["_terminal"] = "stopped"
    ev["env"]["stopped_by_user"] = True
    return ev


def _stopped():
    ev = threading.Event()
    ev.set()
    return ev


def test_stop_before_result_saves_no_assistant_and_audits_stop_once(monkeypatch):
    """停止後に届く通常の `_result` は保存しない（duration_ms も存在しない）。stopped 応答＋停止監査は 1 回。"""
    saved = _mock_store_no_db(monkeypatch)
    audits = _audits(monkeypatch)
    _use(monkeypatch, [_NODE, _fixed_result("到達しないはずの回答")])
    out = _turn(stop_event=_stopped())
    assert _rows(saved, "assistant") == []
    assert [e.get("type") for e in out].count("stopped") == 1
    assert [d["stopped"] for d in audits] == [True]


@pytest.mark.parametrize("with_node", [False, True])
def test_stopped_terminal_is_saved_as_incomplete_answer(monkeypatch, with_node):
    """停止終端だけは保存する（停止後も終端まで読み切る・途中ノードは配信も保存もしない・監査は 1 回）。"""
    saved = _mock_store_no_db(monkeypatch)
    audits = _audits(monkeypatch)
    node = {"type": "node", "id": "main-review-r1", "kind": "think", "label": "査読",
            "detail": "読んでいます", "status": "done"}
    _use(monkeypatch, ([node] if with_node else []) + [_stopped_terminal_result()])
    out = _turn("停止終端 テスト", stop_event=_stopped())
    assistant = _rows(saved, "assistant")
    assert len(assistant) == 1 and "打ち切りました" in assistant[0]["content"]
    assert assistant[0]["answer"]["stop_kind"] == "stopped_by_user"      # 完了として数えない
    assert "_terminal" not in assistant[0]["answer"]                     # 内部キーは保存しない
    assert [d["stopped"] for d in audits] == [True] and audits[-1]["lens"] == "stopped"
    assert audits[-1]["message_id_assistant"] == assistant[0]["id"]
    assert any(e.get("type") == "answer" for e in out)
    assert not [e for e in out if e.get("type") in ("node", "stopped")]


def test_round_personal_flag_marks_answer_personal_and_is_not_saved(monkeypatch):
    """巡ループが全巡で累積した個人由来フラグは最終巡に無くても回答を個人扱いにし、内部キーは保存しない。"""
    _mock_store_no_db(monkeypatch)
    ev = _fixed_result("巡の途中で個人 workspace へ書いた回答")
    ev["env"]["_personal_rounds"] = True
    _use(monkeypatch, [ev])
    msg = _answer_message(_turn(personal=False))
    assert msg["personal"] is True and "_personal_rounds" not in msg["answer"]


def test_round_personal_flag_marks_clarify_card_personal_and_is_not_saved(monkeypatch):
    saved = _mock_store_no_db(monkeypatch)
    _use(monkeypatch, [{**_fixed_question(), "_personal_rounds": True}])
    out = _turn()
    clarify = _rows(saved, "assistant")
    assert len(clarify) == 1 and clarify[0]["personal"] is True
    assert "_personal_rounds" not in clarify[0]["answer"] and all("_personal_rounds" not in e for e in out)


# ---- evidence_committed は `_result.env` のサイドカー（独立イベントとして yield しない） ----

def _evidence_committed_sidecar():
    return {"type": "node", "id": "evidence-committed", "kind": "evidence", "label": "根拠を確定",
            "detail": "1 件の根拠を機械検証済みとして確定しました", "status": "done",
            "event_type": "evidence_committed", "evidence_ids": ["ev-1"]}


def test_stream_message_evidence_committed_sidecar_persisted_and_streamed_after_result(monkeypatch):
    saved = _mock_store_no_db(monkeypatch)
    result = _fixed_result("evidence 付き回答")
    result["env"]["_evidence_committed"] = _evidence_committed_sidecar()
    _use(monkeypatch, [_NODE, result])
    out_events = _turn()
    assert "_evidence_committed" not in saved[-1]["answer"]
    assert "evidence-committed" in [n["id"] for n in saved[-1]["trace"]]
    idx_node = next(i for i, e in enumerate(out_events)
                    if e.get("type") == "node" and e.get("id") == "evidence-committed")
    idx_answer = next(i for i, e in enumerate(out_events) if e.get("type") == "answer")
    assert idx_node < idx_answer                                  # 永続化成功後に配信（孤児化しない順序）


def test_stream_message_stop_before_result_discards_evidence_committed_sidecar_atomically(monkeypatch):
    saved = _mock_store_no_db(monkeypatch)
    stop_event = threading.Event()
    env = {"headline": "回答", "summary": {}, "data": {}, "sources": [],
           "scope": {"world": "v1", "scope_paths": [], "source": "all"},
           "_evidence_committed": _evidence_committed_sidecar()}
    monkeypatch.setattr(CS, "get_provider", lambda settings, **kw: _stoppable_provider(stop_event, env))
    out_events = _turn("stop test", stop_event=stop_event)
    assert _rows(saved, "assistant") == []
    assert any(e.get("type") == "stopped" for e in out_events)
    assert not any(e.get("event_type") == "evidence_committed" for e in out_events)


def test_stream_message_stop_mid_stream_forwards_partial_deltas_but_persists_no_assistant(monkeypatch):
    """停止時は配信済みの部分本文を client は受け取るが、`_result` は discard され履歴には残らない。"""
    saved = _mock_store_no_db(monkeypatch)
    stop_event = threading.Event()
    partial_text = "調査した結果、"

    class _P:
        def run(self, ctx):
            for ch in partial_text:
                yield {"type": "answer_delta", "text": ch}
            stop_event.set()
            yield {"type": "_result",
                   "env": {"headline": partial_text, "summary": {}, "data": {}, "sources": [],
                           "scope": {"world": "v1", "scope_paths": [], "source": "all"}},
                   "decision": {"lens": "qa", "input": "q", "reason": "t"}}

    monkeypatch.setattr(CS, "get_provider", lambda settings, **kw: _P())
    out_events = _turn("mid-stream stop test", stop_event=stop_event)
    assert "".join(e["text"] for e in out_events if e.get("type") == "answer_delta") == partial_text
    assert any(e.get("type") == "stopped" for e in out_events)
    assert not any(e.get("type") == "answer" for e in out_events)
    assert _rows(saved, "assistant") == []


def test_stream_message_persistence_failure_prevents_sidecar_live_delivery(monkeypatch):
    _mock_store_no_db(monkeypatch)

    def failing_add_message(conversation_id, role, content="", **k):
        if role == "assistant":
            raise RuntimeError("db write failed")
        return {"id": 1, "conversation_id": conversation_id, "role": role, "content": content, **k}

    monkeypatch.setattr(store, "add_message", failing_add_message)
    result = _fixed_result("evidence 付き回答")
    result["env"]["_evidence_committed"] = _evidence_committed_sidecar()
    _use(monkeypatch, [_NODE, result])
    collected = []
    with pytest.raises(RuntimeError, match="db write failed"):
        for ev in CS.stream_message(None, "persist fail test", world="v1", conversation_id=999,
                                    user_id="admin", scope_paths=scope_sel.ALL):
            collected.append(ev)
    assert not any(e.get("event_type") == "evidence_committed" for e in collected)
    assert not any(e.get("type") == "answer" for e in collected)


# ---- stream_message の lens 配線（DB 不要） ----

class _FakeCtxCaptureProvider:
    def __init__(self, captured):
        self._captured = captured

    def run(self, ctx):
        self._captured["ctx"] = ctx
        return iter([_fixed_result("mock 回答")])


@pytest.mark.parametrize("message,lens,source,route_lens,saved_content", [
    ("消費税率を変えたい", "impact", "explicit", "impact", "消費税率を変えたい"),
    ("/影響 消費税率を変えたい", "qa", "slash", "investigate", "消費税率を変えたい"),     # スラッシュが勝つ
    ("消費税率を変えたい", None, "auto", None, None),
    ("夜間バッチが心配", "troubleshoot", "explicit", "troubleshoot", None),
])
def test_turn_lens_wires_into_ctx_route(monkeypatch, message, lens, source, route_lens, saved_content):
    saved = _mock_store_no_db(monkeypatch)
    captured: dict = {}
    monkeypatch.setattr(CS, "get_provider", lambda settings, **kw: _FakeCtxCaptureProvider(captured))
    monkeypatch.setattr(CS, "_known_terms", lambda session, world: [])
    _turn(message, lens=lens)
    ctx = captured["ctx"]
    assert ctx.scope_meta["lens_source"] == source
    if route_lens:
        d = ctx.route(message.removeprefix("/影響 "))
        assert d["lens"] == route_lens
        if source == "explicit":
            assert d["reason"] == "明示指定"
    if saved_content:
        assert _rows(saved, "user")[0]["content"] == saved_content   # 接頭辞は保存された質問からも除かれる
