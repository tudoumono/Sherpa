"""回答のワーカーの停止で止まった回答の注記（利用者の停止の注記と分ける）。"""
from __future__ import annotations

import pytest

from sherpa import answer_shape, turn_runner
from sherpa import chat_service as CS
from tests.unit.test_chat_service import _mock_store_no_db, _rows, _stoppable_provider, _turn


@pytest.mark.parametrize("by_shutdown,want,other", [
    (False, answer_shape.STOPPED_NOTICE, answer_shape.SHUTDOWN_STOPPED_NOTICE),
    (True, answer_shape.SHUTDOWN_STOPPED_NOTICE, answer_shape.STOPPED_NOTICE),
], ids=["user_stop", "service_stop"])
def test_stopped_codex_answer_notice_tells_user_stop_from_service_stop(monkeypatch, by_shutdown, want, other):
    """利用者の停止は今の文のまま、回答のワーカーの停止（`shutdown_turns` が立てた合図）は停止の文を注記する。"""
    saved = _mock_store_no_db(monkeypatch)
    stop_event = turn_runner.StopEvent()
    if by_shutdown:
        stop_event.by_shutdown = True
    env = {"headline": "途中まで", "summary": {}, "data": {}, "sources": [], "codex_result": True,
           "scope": {"world": "v1", "scope_paths": [], "source": "all"}}
    monkeypatch.setattr(CS, "get_provider", lambda settings, **kw: _stoppable_provider(stop_event, env))
    _turn("stop notice test", stop_event=stop_event)
    answer = _rows(saved, "assistant")[0]["answer"]
    texts = [n["text"] for n in answer["notices"]]
    assert want in texts and other not in texts
    assert answer["stop_kind"] == "stopped_by_user" and answer["completion"] == "stopped"
