"""道具の結果の大きさの変更の、敵対レビュー 3 巡目の指摘の再現の試験。"""
from __future__ import annotations

import json
import os
import types

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")
os.environ["SHERPA_MCP_WORLD"] = "v1"
from sherpa import doc_ledger, documents, path_rules, scope_sel, worlds
from sherpa import mcp_server as M
from sherpa.parts.read.kb_tools import missing_doc


def _bytes(v) -> int:
    return len(json.dumps(v, ensure_ascii=False).encode("utf-8"))


def _world(tmp_path, monkeypatch, ledger_rows=None):
    monkeypatch.setattr(worlds, "world_dir", lambda w: tmp_path if w == "tw" else None)
    monkeypatch.setenv(path_rules.ENV_KEY, json.dumps({"tw": []}))
    if ledger_rows is not None:
        monkeypatch.setattr(doc_ledger, "ledger_rows", lambda world, *, prefixes=None, deadline: ledger_rows)


def test_a_name_whose_layer_needs_the_content_gets_the_plain_result_in_a_limited_layer(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "run").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    (tmp_path / "src" / "memo.md").write_text("# メモ\n", encoding="utf-8")
    _world(tmp_path, monkeypatch, ledger_rows=[])
    for name in ("src/run", "src/走らせる"):   # 実在するかどうかで応答が変わらない
        assert missing_doc.invalid_doc_result("tw", name, scope_sel.ALL, "docs", deadline=None) == {"error": missing_doc.INVALID_DOC_MESSAGE}
    assert "same_folder" in missing_doc.invalid_doc_result("tw", "src/無い.md", scope_sel.ALL, "docs", deadline=None)


def test_an_unknown_argument_error_stays_within_the_budget(monkeypatch):
    monkeypatch.setenv("SHERPA_MCP_TOOL_BUDGET_BYTES", "11000")
    args = {"q" * 11_000: 1, "x": 2}
    resp = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_docs", "arguments": args}})
    text = resp["result"]["content"][0]["text"]
    body = json.loads(text)
    assert len(text.encode("utf-8")) <= 11_000 and resp["result"]["isError"]
    assert body["arguments"] == ["x"] and body["arguments_omitted"] == 1


def test_same_folder_never_walks_or_reads_files_and_is_left_out_without_a_ledger(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "d.md").write_text("y\n", encoding="utf-8")
    _world(tmp_path, monkeypatch)
    monkeypatch.setattr(doc_ledger.store, "read_ledger_for_listing", lambda *a, **k: {"rows": [], "total": 0})
    walked = []
    monkeypatch.setattr(doc_ledger, "documents_for", lambda *a, **k: walked.append(1) or [])
    assert missing_doc.invalid_doc_result("tw", "a/無い.md", scope_sel.ALL, None, deadline=None) == {
        "error": missing_doc.INVALID_DOC_MESSAGE}
    assert walked == []


def test_a_huge_folder_name_is_dropped_and_the_shape_stays_within_the_limit():
    folder = "/".join(["f" * 200] * 16)
    for got in (missing_doc._bounded(folder, [f"{folder}/a.md"], []), missing_doc._bounded(folder, [], [])):
        assert _bytes(got) <= missing_doc.SAME_FOLDER_MAX_BYTES and got["folder_omitted"] is True and "folder" not in got
