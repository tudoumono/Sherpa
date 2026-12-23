"""動作確認で公開時の照合不能と ES の障害を区別する。"""
from __future__ import annotations

import json

import pytest

from sherpa import connectivity_tools as ct, scope_sel
from sherpa.parts.read.kb_tools import dispatch
from sherpa.publication import binding, sources


class _Server:
    def __init__(self, reply):
        self.reply = reply

    def rpc(self, method, params, timeout):
        body = self.reply(params["arguments"])
        return {"result": {"content": [{"text": json.dumps(body)}]}}


def _row(cid, reply):
    session = ct._Session(_Server(reply), float("inf"))
    session.tools = {"es_search"}
    session.embed = {"provider": "ollama", "model": "sample"}
    session.verify_public = session.es_probe = True
    return ct._run_row(cid, "確認", session, False)


@pytest.mark.parametrize("cid", ["tools_es", "tools_embed"])
def test_source_mismatch_blocks_search_before_query(cid, monkeypatch):
    from sherpa.es import base

    monkeypatch.setattr(base, "available", lambda: pytest.fail("照合不能で検索に進んだ"))

    def reply(args):
        with binding.select("sample", dict(slot="A", id="one", status="ready")), sources.checking("sample"):
            body, *_ = dispatch.run_tool("es_search", args, "sample", scope_sel.ALL)
            return body

    row = _row(cid, reply)
    assert row["status"] == "incomplete"
    assert "公開時の原本" in row["reason"] and "実行していません" in row["reason"]
    assert ("埋め込み" if cid == "tools_embed" else "キーワード") in row["reason"]


@pytest.mark.parametrize("fields, status, detail", [
    ({"degrade_reason": "es_query_failed"}, "incomplete", "索引"),
    ({"degrade_reason": "es_query_rejected"}, "incomplete", "拒否"),
    ({"mode_used": "keyword"}, "incomplete", "検索方式"),
    ({"error_code": "private"}, "ng", "失敗"),
    ({"deadline_exceeded": True}, "incomplete", "制限時間"),
])
def test_vector_result_reports_the_failed_call(fields, status, detail):
    row = _row("tools_embed", lambda args: {"hits": [], "notice": "private", **fields})
    step = row["stages"][-1]
    assert "es_search" in step["label"] and step["status"] == row["status"] == status
    assert detail in row["reason"] and "private" not in str(row)
