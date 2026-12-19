"""導入先で定義を1件足したときのチャットの入口と出力の扱い。"""
from dataclasses import replace

import pytest
from pydantic import ValidationError

from scripts.dev import gen_answer_kinds_web
from sherpa import answer_kinds as kinds, chat_router
from sherpa.routers.chat import ChatReq


def test_third_action_uses_registered_process_and_not_a_model(monkeypatch):
    extra = replace(kinds.kind("author"), name="sample_task", label="追加の作成", answer_label="追加の作成")
    monkeypatch.setattr(kinds, "KINDS", (*kinds.KINDS, extra))
    monkeypatch.setitem(kinds._BY_NAME, extra.name, extra)
    monkeypatch.setattr(kinds, "REQUEST_LENSES", kinds.names("requestable"))
    assert gen_answer_kinds_web.render_buttons("").count("data-lens=") == 3
    assert "追加の作成" in gen_answer_kinds_web.render_js()
    decision = chat_router.decision_for(extra.name, "作成", reason="明示指定")
    handler = kinds.kind(decision["lens"])
    assert handler.prompt == kinds.kind("author").prompt and handler.keeps_files
    assert not kinds.kind("investigate").keeps_files
    with pytest.raises(ValidationError):
        ChatReq(message="例", lens="unregistered")
