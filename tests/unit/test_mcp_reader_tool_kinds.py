"""原本の読取の道具の出し分け: 範囲に確かに無いと分かった種類の道具だけを隠し、分からなければ出す。
範囲は 3 値（`SHERPA_MCP_SCOPE_ALL=1`＝全体・`SHERPA_MCP_SCOPE`＝一部・どちらも無い＝未選択）。"""
from __future__ import annotations

import json

from sherpa import mcp_context, mcp_server, path_rules
from test_agentic_search import _isolate_world_kb

_PDF_TOOLS = {"pdf_pages", "pdf_bookmarks", "pdf_page_ocr"}


def _shown(env: dict) -> set:
    with mcp_context.use(mcp_context.McpContext(env)):
        return {d["name"] for d in mcp_server._tool_defs()}


def _world(monkeypatch, tmp_path, files: dict, ledger: list) -> str:
    world = "reader-kinds"
    _isolate_world_kb(monkeypatch, tmp_path, world, files)
    monkeypatch.setattr(mcp_server.es_base, "available", lambda *a, **k: True)
    monkeypatch.setattr(mcp_server.store, "list_document_names", lambda w: list(ledger))
    return world


def test_a_kind_placed_after_ingest_keeps_its_reader_tools(monkeypatch, tmp_path):
    world = _world(monkeypatch, tmp_path, {"a/x.cbl": "X\n", "a/y.pdf": b"%PDF-1.4\n"}, ["a/x.cbl"])
    shown = _shown({"SHERPA_MCP_WORLD": world, "SHERPA_MCP_SCOPE": "a"})
    assert _PDF_TOOLS <= shown
    assert "xlsx_range" not in shown and "docx_paragraphs" not in shown


def test_a_kind_is_kept_when_the_files_could_not_be_checked(monkeypatch, tmp_path):
    world = _world(monkeypatch, tmp_path, {"a/x.cbl": "X\n"}, ["a/x.cbl"])

    def _too_slow(*a, **k):
        raise mcp_server.scope_infer.ScopeWalkDeadlineExceeded("walk")
    monkeypatch.setattr(mcp_server.documents, "scope_rel_set", _too_slow)
    assert {"xlsx_range", "docx_paragraphs", "pptx_slides"} | _PDF_TOOLS <= _shown({"SHERPA_MCP_WORLD": world,
                                                                                    "SHERPA_MCP_SCOPE_ALL": "1"})


def test_kinds_under_the_outside_scope_priority_keep_their_reader_tools(monkeypatch, tmp_path):
    world = _world(monkeypatch, tmp_path, {"a/x.cbl": "X\n", "common/b.xlsx": b"PK"}, ["a/x.cbl", "common/b.xlsx"])
    rules = {world: [{"path": "common", "kind": path_rules.KIND_PRIORITY, "outside_scope": True, "target_type": "folder"}]}
    shown = _shown({"SHERPA_MCP_WORLD": world, "SHERPA_MCP_SCOPE": "a", path_rules.ENV_KEY: json.dumps(rules)})
    assert {"xlsx_sheets", "xlsx_range"} <= shown and "pdf_pages" not in shown


def test_turns_that_do_not_read_shared_documents_do_not_read_the_ledger(monkeypatch, tmp_path):
    read = []
    monkeypatch.setattr(mcp_server.store, "list_document_names", lambda world: read.append(world) or [])
    walked = []
    monkeypatch.setattr(mcp_server.documents, "scope_rel_set", lambda *a, **k: walked.append(a) or set())
    for toolset in ("personal", "plain"):
        _shown({"SHERPA_MCP_WORLD": "v1", "SHERPA_MCP_SCOPE_ALL": "1", "SHERPA_MCP_TOOLSET": toolset,
                "SHERPA_MCP_PERSONAL_INDEX": "/x", "SHERPA_MCP_PERSONAL_DIR": "/y"})
    assert "pdf_pages" in _shown({"SHERPA_MCP_WORLD": "v1"})   # 未選択
    assert read == [] and walked == []


def test_the_whole_scope_reads_the_whole_folder(monkeypatch, tmp_path):
    world = _world(monkeypatch, tmp_path, {"a/x.cbl": "X\n", "b/y.pdf": b"%PDF-1.4\n", "c/z.docx": b"PK"},
                   ["a/x.cbl", "b/y.pdf"])
    shown = _shown({"SHERPA_MCP_WORLD": world, "SHERPA_MCP_SCOPE_ALL": "1"})
    assert {"pdf_pages", "docx_paragraphs"} <= shown and "xlsx_range" not in shown


def test_reader_discovery_keeps_only_extensions_for_later_calls(monkeypatch, tmp_path):
    world = _world(monkeypatch, tmp_path, {"a/手順.PpTx": b"PK", "a/notes.txt": "test"}, ["a/表.XLSX"])
    ctx = mcp_context.McpContext({"SHERPA_MCP_WORLD": world, "SHERPA_MCP_SCOPE_ALL": "1"})
    with mcp_context.use(ctx):
        shown = {d["name"] for d in mcp_server._tool_defs()}
        assert {"pptx_slides", "xlsx_range"} <= shown
        assert "pdf_pages" not in shown
        assert list(ctx.after_ingest_walks.values()) == [{".pptx"}]
