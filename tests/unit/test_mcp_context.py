"""道具の文脈: 質問カードの回数・書込失敗の印が文脈ごとに分かれる。"""
from __future__ import annotations

import os

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")

from sherpa import mcp_context, mcp_server as M   # noqa: E402


def _call(ctx, name, arguments, rid=1):
    req = {"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    return M.handle(req, ctx)


def _text(resp):
    return resp["result"]["content"][0]["text"]


def test_ask_count_and_call_log_failure_are_per_context(tmp_path):
    (tmp_path / "bad").write_text("x", encoding="utf-8")
    a = mcp_context.McpContext({"SHERPA_MCP_WORLD": "v1", "SHERPA_MCP_CALL_LOG_DIR": str(tmp_path / "a"),
                                "SHERPA_MCP_TURN_ID": "t1"})
    b = mcp_context.McpContext({"SHERPA_MCP_WORLD": "v1", "SHERPA_MCP_CALL_LOG_DIR": str(tmp_path / "bad" / "b"),
                                "SHERPA_MCP_TURN_ID": "t1"})
    a.log_id, b.log_id = 1, 2
    ask = {"prompt": "対象範囲は？", "mode": "single", "options": [{"label": "A"}, {"label": "B"}]}

    assert M._ASK_RESULT_FIRST in _text(_call(a, "ask_user", ask))
    assert M._ASK_RESULT_AGAIN in _text(_call(a, "ask_user", ask))
    assert M._ASK_RESULT_FIRST in _text(_call(b, "ask_user", ask))
    assert (a.ask_state["count"], b.ask_state["count"]) == (2, 1)

    search = {"query": "TAX-RATE"}
    _call(a, "ripgrep_search", search)
    _call(b, "ripgrep_search", search)

    assert a.call_log_write_failed_once is False and b.call_log_write_failed_once is True
