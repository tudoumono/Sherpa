"""道具の結果の大きさの変更の、敵対レビュー 4 巡目の指摘の再現の試験（出口の 1 か所・期限の受け渡し・直下の走査の失敗）。"""
from __future__ import annotations

import json
import os
import time
import types

import pytest

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")
os.environ["SHERPA_MCP_WORLD"] = "v1"
from sherpa import doc_ledger, path_rules, scope_sel, tool_dispatch, tool_names, worlds
from sherpa import mcp_server as M
from sherpa.parts.read.kb_tools import missing_doc

_BUDGET = 11_000
_HUGE = "q" * _BUDGET


def _text(name, arguments):
    resp = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
    return resp["result"]["content"][0]["text"]


def _cases():
    """（道具の形・範囲・道具の名前・引数）の表。成功・誤り・拒否（未提供の道具・引数・範囲）の各分岐を並べる。"""
    rows = []
    for name in tool_names.PUBLISHED_TOOLS:
        rows += [("full", "all", name, {_HUGE: 1}),                    # 型に無い引数
                 ("plain", "all", name, {}),                         # 今の形で出していない道具（plain）
                 ("personal", "all", name, {}),                      # 同じく（個人ファイルだけ）
                 ("full", "none", name, {"doc_id": "a.md", "query": "x", "name": "x", "pattern": "*"})]   # 範囲が未選択
    for toolset in ("full", "plain", "personal", "plan"):
        rows.append((toolset, "all", _HUGE, {}))                     # 大きな名前の未提供の道具
    return rows


@pytest.mark.parametrize("toolset,scope,name,arguments", _cases(),
                         ids=[f"{t}-{s}-{n[:20]}-{i}" for i, (t, s, n, _a) in enumerate(_cases())])
def test_every_tool_and_every_refusal_stays_within_the_budget(monkeypatch, toolset, scope, name, arguments):
    for k in ("SHERPA_MCP_TOOL_BUDGET_BYTES", "SHERPA_MCP_READER_BUDGET_BYTES", "SHERPA_MCP_SEARCH_BUDGET_BYTES"):
        monkeypatch.setenv(k, str(_BUDGET))
    monkeypatch.setenv("SHERPA_MCP_TOOLSET", toolset)
    if scope == "none":
        monkeypatch.delenv("SHERPA_MCP_SCOPE_ALL", raising=False)
        monkeypatch.delenv("SHERPA_MCP_SCOPE", raising=False)
    monkeypatch.setattr(tool_dispatch, "run_tool", lambda *a, **k: ({"error": "x" * 20_000}, set(), [], []))
    text = _text(name, arguments)
    assert len(text.encode("utf-8")) <= _BUDGET
    if text.startswith("{"):
        body = json.loads(text)
        assert _HUGE not in json.dumps(body, ensure_ascii=False)


@pytest.mark.parametrize("tool,arguments", [("file_head", {"doc_id": "4期/03_開発/01_ソース/無い.cbl"}),
                                            ("pdf_thumbnails", {"doc_id": "4期/無い.pdf"}),
                                            ("xlsx_sheets", {"doc_id": "4期/無い.xlsx"}),
                                            ("read_doc", {"doc_id": "4期/無い.md"})])
def test_the_folder_listing_always_gets_the_tool_deadline(monkeypatch, tool, arguments):
    seen = []
    monkeypatch.setattr(missing_doc, "invalid_doc_result",
                        lambda *a, deadline, **k: seen.append(deadline) or {"error": missing_doc.INVALID_DOC_MESSAGE})
    deadline = time.monotonic() + 1000
    tool_dispatch.run_tool(tool, arguments, "v1", scope_sel.ALL, deadline=deadline)
    assert seen == [deadline]


def test_same_folder_reads_only_ledger_rows_and_never_files(monkeypatch):
    import os as _os

    from sherpa import corpus_docs

    def boom(*a, **k):
        raise AssertionError("原本を読む・歩く処理を呼んだ")
    for mod, attr in ((_os, "scandir"), (corpus_docs, "classify_file"), (doc_ledger, "_classify_pending"),
                      (doc_ledger, "documents_for")):
        monkeypatch.setattr(mod, attr, boom)
    rows = [{"name": "4期/A/C/run", "doctype": None, "branch": None, "status": "ready"},
            {"name": "4期/A/B/資料.md", "doctype": "設計書", "branch": "document", "status": "ready"}]
    monkeypatch.setattr(doc_ledger.store, "read_ledger_for_listing",
                        lambda world, prefixes=None: {"rows": [r for r in rows if not prefixes or any(
                            r["name"].startswith(p + "/") for p in prefixes)], "total": len(rows)})
    got = missing_doc.invalid_doc_result("v1", "4期/A/B/無い.md", ["4期/A/B"], "docs", deadline=None)["same_folder"]
    assert got == {"folder": "4期/A/B", "docs": ["4期/A/B/資料.md"], "count": 1, "folders": [], "folder_count": 0}
    empty = missing_doc.invalid_doc_result("v1", "4期/A/B/新/無い.md", ["4期/A/B/新"], "docs", deadline=None)
    assert empty["same_folder"]["folder"] == "4期/A/B/新"   # 範囲の境より上へは上がらない
