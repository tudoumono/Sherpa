"""確かめの台本 `scripts/bench/codex_resume_probe.py` が、同じ出力先で流し直しても今回の道具の呼び出しを確かめること。"""
from __future__ import annotations

import json
import tomllib
import urllib.request

from scripts.bench import codex_resume_probe as P


def _post(home, body: dict) -> None:
    url = tomllib.loads((home / "config.toml").read_text())["model_providers"]["probe"]["base_url"] + "/responses"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"content-type": "application/json"})
    urllib.request.urlopen(req, timeout=5).read()


def test_a_rerun_does_not_take_the_previous_marker_or_pass_without_this_runs_call(tmp_path, monkeypatch):
    (tmp_path / "resume").mkdir()
    (tmp_path / "resume" / "called").write_text("前回の印")
    seen = []

    def run_codex(argv, home, timeout, kill_when=None):
        if kill_when is not None:
            seen.append(kill_when.exists())
            return -9, [{"type": "thread.started", "thread_id": "th-1"}], True
        _post(home, {"input": [{"type": "message", "role": "user",
                                "content": [{"type": "input_text", "text": P.RESUME_PROMPT}]}]})
        return 0, [{"type": "item.completed", "item": {"type": "agent_message", "text": P.FINAL_TEXT}}], False

    monkeypatch.setattr(P, "run_codex", run_codex)
    result = P.probe_resume("codex", tmp_path)
    assert seen == [False]
    assert result["ok"] is False
