"""道具の結果の大きさを接続先に合わせる（Codex(Ollama) は約 12,000 バイトで中央を落とす）ことと、打ち切った結果の続きの呼び出しの単体試験。

v1 フィクスチャ（ファイルの grep・Neo4j 不要）を MCP の入口（`mcp_server.handle`）から呼ぶ。
"""
from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")
os.environ["SHERPA_MCP_WORLD"] = "v1"
os.environ.pop("SHERPA_MCP_SCOPE", None)
from sherpa import mcp_server as M
from sherpa.providers.codex import usage as codex_usage

_BUDGET_VARS = ("SHERPA_MCP_TOOL_BUDGET_BYTES", "SHERPA_MCP_READER_BUDGET_BYTES", "SHERPA_MCP_SEARCH_BUDGET_BYTES")
_DOC = "4期/02_保守/03_運用手順/締めバッチ運用手順.md"


def _wire(name, arguments):
    """Codex が受け取る本文（content[].text）。"""
    resp = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
    return resp["result"]["content"][0]["text"]


def _set_budget(monkeypatch, env: dict):
    for k in _BUDGET_VARS:
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)


def _small_budget(monkeypatch, n: int):
    _set_budget(monkeypatch, {k: str(n) for k in _BUDGET_VARS})


def _follow(name, arguments, budget):
    """続きの呼び出し（`continue_with`）を最後までたどり、各回の本文の結果を並べる。毎回の本文が予算以下であることも確かめる。"""
    M.mcp_context.DEFAULT.same_calls = M.mcp_same_call.SameCalls()  # 前の呼び出しと同じ最初の呼び出しも全文で受ける
    pages = []
    while True:
        text = _wire(name, arguments)
        assert len(text.encode("utf-8")) <= budget
        body = json.loads(text)
        assert "error" not in body, body
        pages.append(body)
        nxt = body.get("continue_with")
        if nxt is None:
            return pages
        assert len(pages) < 200
        name, arguments = nxt["tool"], nxt["arguments"]


def test_ollama_budget_is_below_the_codex_cut_for_every_tool_and_openai_is_unchanged():
    ollama = codex_usage._resolve_mcp_budget({}, ollama=True)
    assert {int(ollama[k]) for k in _BUDGET_VARS} == {11_000}
    openai = codex_usage._resolve_mcp_budget({})
    assert [int(openai[k]) for k in _BUDGET_VARS] == [64 * 1024, 30_000, 36_000]
    small = codex_usage._resolve_mcp_budget({"agentic_budget_per_result": 8 * 1024}, ollama=True)
    assert {int(small[k]) for k in _BUDGET_VARS} == {8 * 1024}


def test_ollama_budget_reaches_the_tool_server_env(monkeypatch):
    from sherpa.providers.codex import codex_cli
    seen = {}

    class _Stop(Exception):
        pass

    def fake(system_settings, depth_profile=None, *, ollama=False):
        seen["ollama"] = ollama
        raise _Stop
    monkeypatch.setattr(codex_cli, "_resolve_mcp_budget", fake)
    for base_url, expected in (("http://localhost:11434", True), (None, False)):
        owner = type("P", (), {"_system_settings": {}, "_ollama_base_url": base_url})()
        st = type("S", (), {"_plain": True, "_tmp": "/tmp"})()
        ctx = type("C", (), {"scope_meta": {}})()
        with pytest.raises(_Stop):
            codex_cli._launch_mcp_env(owner, ctx, st)
        assert seen.pop("ollama") is expected


def test_list_docs_fits_the_budget_and_the_continuation_lists_every_doc_once(monkeypatch):
    _small_budget(monkeypatch, 1500)
    full = json.loads(_wire("list_docs", {"limit": 500}))  # 予算に収めて途中まで
    assert full["truncated"] is True and full["byte_clipped"] is True
    assert full["continue_with"] == {"tool": "list_docs", "arguments": {"limit": 500, "offset": full["next_offset"]}}
    pages = _follow("list_docs", {"limit": 500}, 1500)
    assert len(pages) > 1
    names = [d["rel_path"] for p in pages for d in p["docs"]]
    assert len(names) == len(set(names)) == pages[0]["count"]


def test_read_doc_continuation_reads_the_whole_doc_in_order(monkeypatch):
    _small_budget(monkeypatch, 700)
    whole = json.loads(_wire("read_doc", {"doc_id": _DOC}))
    pages = _follow("read_doc", {"doc_id": _DOC}, 700)
    assert len(pages) > 1 and pages[0]["continue_with"]["arguments"]["doc_id"] == _DOC
    lines = [ln for p in pages for ln in p["text"].split("\n")]
    assert [int(ln.split(":", 1)[0]) for ln in lines] == list(range(1, whole["total_lines"] + 1))


def test_ripgrep_search_continuation_returns_every_hit_once(monkeypatch):
    _set_budget(monkeypatch, {})
    everything = json.loads(_wire("ripgrep_search", {"query": "TAX"}))
    assert "continue_with" not in everything
    _small_budget(monkeypatch, 900)
    pages = _follow("ripgrep_search", {"query": "TAX"}, 900)
    assert len(pages) > 1
    got = [(h["doc_id"], h["line"]) for p in pages for h in p["hits"]]
    assert got == [(h["doc_id"], h["line"]) for h in everything["hits"]]


def test_continuation_uses_the_prefixed_tool_name_for_ollama(monkeypatch):
    _small_budget(monkeypatch, 1500)
    monkeypatch.setenv("SHERPA_MCP_TOOL_PREFIXED", "1")
    assert json.loads(_wire("list_docs", {}))["continue_with"]["tool"] == "mcp__sherpa.list_docs"


def test_read_around_continuation_goes_to_read_doc_from_the_next_line(monkeypatch):
    _small_budget(monkeypatch, 800)
    body = json.loads(_wire("read_around", {"doc_id": _DOC, "line": 3, "window": 30}))
    assert body["text_truncated"] is True
    nxt = body["continue_with"]
    assert nxt["tool"] == "read_doc" and nxt["arguments"]["doc_id"] == _DOC
    assert nxt["arguments"]["start_line"] == body["next_line"]
    follow = json.loads(_wire(nxt["tool"], nxt["arguments"]))
    assert follow["text"].startswith(f"{body['next_line']}: ")


@pytest.mark.parametrize("name,arguments", [
    ("list_docs", {}), ("glob_search", {"pattern": "*.md"}), ("folder_tree", {}), ("ripgrep_search", {"query": "TAX"}),
    ("read_doc", {"doc_id": _DOC}), ("read_around", {"doc_id": _DOC, "line": 5}), ("doc_outline", {"doc_id": _DOC}),
])
def test_final_text_stays_within_the_ollama_budget_with_the_continuation(monkeypatch, name, arguments):
    _set_budget(monkeypatch, codex_usage._resolve_mcp_budget({}, ollama=True))
    monkeypatch.setenv("SHERPA_MCP_TOOL_BUDGET_BYTES", "600")  # 小さい資料でも打ち切りが起きる大きさにそろえる
    monkeypatch.setenv("SHERPA_MCP_READER_BUDGET_BYTES", "600")
    monkeypatch.setenv("SHERPA_MCP_SEARCH_BUDGET_BYTES", "600")
    text = _wire(name, arguments)
    assert len(text.encode("utf-8")) <= 600
    json.loads(text)


def test_no_continuation_for_errors_or_complete_results(monkeypatch):
    _set_budget(monkeypatch, {})
    assert "continue_with" not in json.loads(_wire("read_doc", {"doc_id": _DOC}))
    assert "continue_with" not in json.loads(_wire("read_doc", {"doc_id": "無い/資料.md"}))


def test_ripgrep_search_keeps_the_names_of_docs_whose_hits_were_cut(monkeypatch):
    _small_budget(monkeypatch, 4000)
    body = json.loads(_wire("ripgrep_search", {"query": "TAX"}))
    assert body["truncated"] is True and next(iter(body)) == "matched_docs"
    listed = {d["doc_id"] for d in body["matched_docs"]}
    shown = {h["doc_id"] for h in body["hits"]}
    assert shown < listed  # 本文を削った資料も名前は残る
    _set_budget(monkeypatch, {})
    everything = json.loads(_wire("ripgrep_search", {"query": "TAX"}))
    assert sum(d["hit_count"] for d in everything["matched_docs"]) == len(everything["hits"])
