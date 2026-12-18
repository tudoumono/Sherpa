"""Codex の準備の失敗が、成功したように見えない（失敗を回答の注記・失敗の回答で見せる）ことの試験。偽 codex 実行ファイル方式。"""
from __future__ import annotations

import os

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import test_codex_plan_turn as G  # noqa: E402

from sherpa import codex_agents_md  # noqa: E402


def _kinds(env) -> list:
    return [n["kind"] for n in env.get("notices") or []]


def test_agents_md_failure_does_not_run_codex(tmp_path, monkeypatch):
    """AGENTS.md を置けなかったら Codex を起動せず、準備できなかったことを回答に出す。"""
    def _boom(*_a, **_k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(codex_agents_md, "write_agents_md", _boom)
    _, env, calls = G._t(tmp_path, monkeypatch, [G._st("TH-AG", G._final("答えです。"))], "rf-agents", 32002)
    assert calls == []
    assert "run_files_failed" in _kinds(env)
    assert env["completion"] == "failed"
