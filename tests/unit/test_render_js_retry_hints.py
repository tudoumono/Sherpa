"""`web/chat/render-answer.js` の `retryHintsHTML` を実ファイルから切り出して node で実行し、古い回答に残る深さの案内
（`kind="depth"`・押しても深さが変わらない）をボタンにしないことを確かめる。切り出しの流儀は `test_render_js_budget_note.py` と同じ。"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_render_js_budget_note import ANSWER_JS, _extract_esc  # noqa: E402

pytestmark = pytest.mark.unit


def _retry_hints_html(hints) -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node が見つからない")
    src = ANSWER_JS.read_text(encoding="utf-8")
    start = src.index("function retryHintsHTML")
    end = src.index("\n}", start) + len("\n}")
    script = _extract_esc() + "\n" + src[start:end] + f"\nconsole.log(JSON.stringify(retryHintsHTML({json.dumps(hints)})));"
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


def test_old_depth_hint_is_not_rendered_but_other_hints_are():
    html = _retry_hints_html([{"kind": "scope", "label": "範囲を全体に広げる", "action": {"scope_all": True}},
                              {"kind": "depth", "label": "調べる深さを上げて探す（今は標準）",
                               "action": {"depth_profile": "max"}}])
    assert "範囲を全体に広げる" in html and "調べる深さを上げて探す" not in html and 'data-retry-kind="depth"' not in html
    assert _retry_hints_html([{"kind": "depth", "label": "深さ", "action": {"depth_profile": "max"}}]) == ""
