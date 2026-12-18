"""道具の結果の大きさの変更の、敵対レビュー 2 巡目の指摘の再現の試験。"""
from __future__ import annotations

import json
import os
import types

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")
os.environ["SHERPA_MCP_WORLD"] = "v1"
from sherpa import doc_ledger, graph_tools, path_rules, scope_sel, worlds
from sherpa import mcp_server as M
from sherpa.parts.read.kb_tools import missing_doc


def _bytes(v) -> int:
    return len(json.dumps(v, ensure_ascii=False).encode("utf-8"))


def test_same_folder_takes_the_layer_from_the_ledger_rows_only(monkeypatch):
    rows = [{"name": "src/run", "doctype": "シェル", "branch": "source", "status": "ready"},
            {"name": "src/memo.md", "doctype": "設計書", "branch": "document", "status": "ready"},
            {"name": "src/不明", "doctype": None, "branch": None, "status": "ready"}]   # 種類が決まっていない行
    monkeypatch.setattr(doc_ledger, "ledger_rows", lambda world, *, prefixes=None, deadline: rows)
    docs = missing_doc.invalid_doc_result("v1", "src/無い.md", scope_sel.ALL, "docs", deadline=None)["same_folder"]["docs"]
    code = missing_doc.invalid_doc_result("v1", "src/無い.cbl", scope_sel.ALL, "code", deadline=None)["same_folder"]["docs"]
    both = missing_doc.invalid_doc_result("v1", "src/無い.md", scope_sel.ALL, None, deadline=None)["same_folder"]["docs"]
    assert docs == ["src/memo.md"] and code == ["src/run"] and both == ["src/memo.md", "src/run", "src/不明"]


def test_the_short_reply_is_not_sent_when_it_would_exceed_the_budget(monkeypatch):
    for k in ("SHERPA_MCP_TOOL_BUDGET_BYTES", "SHERPA_MCP_SEARCH_BUDGET_BYTES", "SHERPA_MCP_READER_BUDGET_BYTES"):
        monkeypatch.setenv(k, "11000")
    args = {"name_pattern": "z" * 11_000}
    texts = []
    for _ in range(2):
        resp = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_docs", "arguments": args}})
        texts.append(resp["result"]["content"][0]["text"])
    assert all(len(t.encode("utf-8")) <= 11_000 for t in texts)
    assert json.loads(texts[1]) == json.loads(texts[0])   # 収まらない短い返しの代わりに、予算内の元の応答


def test_a_related_row_with_huge_fixed_fields_keeps_the_mention_count():
    row = {"canonical_id": "c" * 650, "name": "設計", "path": "p" * 600,
           "mentions": [{"target": "t", "target_id": "t", "line": 1}]}
    slim = graph_tools._slim_item(row, 1100)
    assert slim["mentions_omitted"] == 1 and _bytes(slim) + 1 <= 1100
    assert slim.get("mentions") == [] or slim["item_slimmed"] == "omitted"   # 識別子を切らずに入らなければ要素ごと外す


def test_same_folder_is_within_its_byte_limit_in_its_final_form():
    docs = [f"d/{'a' * 143}{i:02d}.md" for i in range(20)]   # 削った後に truncated を足すと上限を超える長さ
    got = missing_doc._bounded("d", docs, [])
    assert got["truncated"] is True and _bytes(got) <= missing_doc.SAME_FOLDER_MAX_BYTES and got["count"] == 20


def test_the_last_resort_clip_never_ends_inside_a_string():
    from sherpa import mcp_result_clip
    result = {"weird": [f"sysA/docs/{'x' * 50}_{i:03d}.md" for i in range(100)]}
    for budget in range(300, 700, 37):
        out, clipped = mcp_result_clip._clip_tool_result(result, "unknown_tool", {}, max_bytes=budget)
        text = out["text"]
        assert clipped and _bytes(out) <= budget
        assert mcp_result_clip._cut_before_open_string(text) == text   # 開いたままの文字列が無い
        assert all(p in json.dumps(result, ensure_ascii=False) for p in text.split('"')[1::2])
