"""Ollama の文脈あふれ（`codex_error_info` が `other` で、本文だけが文脈の超過を示す失敗）を文脈枠超過として扱うことの試験。偽 codex 実行ファイル方式。"""
from __future__ import annotations

import logging

import pytest
import test_codex_workspace_authoring as H

from sherpa.providers.codex import process as PR

_OLLAMA_OVERFLOW = {"type": "turn.failed", "error": {
    "codex_error_info": "other",
    "message": "the request exceeds the available context size, try increasing it 設計/機密資料.xlsx"}}


# 実物の記録（Ollama の HTTP 400 を Codex が渡した turn の error.message・数は記録のまま）
_OLLAMA_REAL = ('{"error":{"message":"request (36189 tokens) exceeds the available context size (32768 tokens), '
                'try increasing it","type":"invalid_request_error","param":null}}')


def test_the_ollama_overflow_sentence_is_classified():
    assert PR._classify_turn_failure(_OLLAMA_REAL) == PR._CONTEXT_WINDOW_EXCEEDED_CODE


def test_ollama_context_overflow_is_classified_even_when_the_info_is_other(tmp_path, monkeypatch):
    from sherpa import stop_kind
    _, env = H._run_fake(tmp_path, monkeypatch, H._PY + H._emit(_OLLAMA_OVERFLOW), "ollama-overflow-u1")
    assert env.get("codex_error_code") == "context_window_exceeded"
    assert "範囲（フォルダ）を絞る" in env["headline"] and "コード: other" not in env["headline"]
    assert stop_kind.resolve(env) == "budget"


def test_ollama_context_overflow_after_an_answer_keeps_the_body_and_says_why(tmp_path, monkeypatch, caplog):
    body = H._PY + H._msg("消費税率は10%です。") + H._emit(_OLLAMA_OVERFLOW)
    with caplog.at_level(logging.WARNING, logger="sherpa"):
        _, env = H._run_fake(tmp_path, monkeypatch, body, "ollama-overflow-body-u1")
    assert "消費税率は10%です。" in env["body"]
    assert "context_window" in [n["kind"] for n in env["notices"]]
    assert env["limits"]["total_budget_hit"] is True
    from sherpa import stop_kind
    assert stop_kind.resolve(env) == "budget"
    logged = [r.message for r in caplog.records if "codex turn failed" in r.message]
    assert logged and "context_window_exceeded" in logged[-1] and "機密資料" not in " ".join(logged)


@pytest.mark.parametrize("text", ["Maximum tokens per minute exceeded", "too many tokens",
                                  "invalid context length: must be positive", "input length exceeds the context length"])
def test_other_sentences_are_not_an_overflow(text):
    assert PR._classify_turn_failure(text) is None


def test_an_explicit_overflow_code_replaces_an_earlier_other(tmp_path, monkeypatch):
    first = {"type": "error", "error": {"codex_error_info": "other", "message": "stream error"}}
    later = {"type": "turn.failed", "error": {"codex_error_info": "context_window_exceeded", "message": "too many tokens"}}
    _, env = H._run_fake(tmp_path, monkeypatch, H._PY + H._emit(first) + H._emit(later), "overflow-explicit-u1")
    assert env.get("codex_error_code") == "context_window_exceeded"


def test_an_overflow_answer_does_not_suggest_reading_deeper(tmp_path, monkeypatch):
    body = H._PY + H._msg("消費税率は10%です。") + H._emit(_OLLAMA_OVERFLOW)
    _, env = H._run_fake(tmp_path, monkeypatch, body, "overflow-no-deeper-u1")
    texts = [i["text"] for i in env["investigation_summary"]["items"]]
    assert not any("読み取り量" in t for t in texts)


def test_an_overflow_code_in_error_code_replaces_an_earlier_other(tmp_path, monkeypatch):
    first = {"type": "error", "error": {"codex_error_info": "other", "message": "stream error"}}
    later = {"type": "turn.failed", "error": {"code": "context_window_exceeded"}}
    _, env = H._run_fake(tmp_path, monkeypatch, H._PY + H._emit(first) + H._emit(later), "overflow-code-u1")
    assert env.get("codex_error_code") == "context_window_exceeded"


def test_another_known_code_is_not_read_as_an_overflow_from_its_text():
    assert PR.context_overflow(["usage_limit_exceeded"], "Maximum tokens per minute exceeded") is False
    assert PR.context_overflow(["other"], _OLLAMA_REAL) is True
    assert PR.context_overflow([None, "context_window_exceeded"], None) is True


def test_an_overflow_code_at_the_top_level_wins_over_other_in_the_error(tmp_path, monkeypatch):
    event = {"type": "turn.failed", "codex_error_info": "context_window_exceeded",
             "error": {"codex_error_info": "other", "message": "stream error"}}
    _, env = H._run_fake(tmp_path, monkeypatch, H._PY + H._emit(event), "overflow-top-u1")
    assert env.get("codex_error_code") == "context_window_exceeded"


def test_the_recovery_path_keeps_the_overflow_notice_and_budget(tmp_path, monkeypatch):
    from sherpa import stop_kind
    from sherpa.providers.codex import turn_finish

    def broken_refs(*_a, **_k):
        raise RuntimeError("出典を解決できない")
    monkeypatch.setattr(turn_finish, "_resolve_answer_refs", broken_refs)
    body = H._PY + H._msg("消費税率は10%です。") + H._emit(_OLLAMA_OVERFLOW)
    _, env = H._run_fake(tmp_path, monkeypatch, body, "overflow-recover-u1")
    assert "消費税率は10%です。" in env["body"]
    assert "context_window" in [n["kind"] for n in env["notices"]]
    assert env.get("codex_error_code") == "context_window_exceeded" and stop_kind.resolve(env) == "budget"

_RATE_TEXT = {"type": "error", "message": "Maximum tokens per minute exceeded"}
_USAGE_CODE = {"type": "turn.failed", "error": {"codex_error_info": "usage_limit_exceeded"}}


_OVERFLOW_TEXT = {"type": "error", "message": _OLLAMA_REAL}


@pytest.mark.parametrize("events", [(_RATE_TEXT, _USAGE_CODE), (_USAGE_CODE, _RATE_TEXT),
                                    (_OVERFLOW_TEXT, _USAGE_CODE), (_USAGE_CODE, _OVERFLOW_TEXT)])
def test_an_explicit_other_code_anywhere_in_the_run_wins_over_the_text(tmp_path, monkeypatch, caplog, events):
    body = H._PY + "".join(H._emit(ev) for ev in events)
    with caplog.at_level(logging.WARNING, logger="sherpa"):
        _, env = H._run_fake(tmp_path, monkeypatch, body, "overflow-run-u1")
    assert env.get("codex_error_code") == "usage_limit_exceeded"
    logged = [r.message for r in caplog.records if "codex turn failed" in r.message]
    assert len(logged) == 1 and "usage_limit_exceeded" in logged[0]
