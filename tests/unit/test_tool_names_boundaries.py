"""道具名の書き換えは固定の文だけに行い、パス・利用者の質問・履歴・資料の本文には行わない。個人ファイルだけの Ollama の回答にも効く。引数の検査は先行実行・質問・台帳の道具にも効く。"""
from __future__ import annotations

import json
import os

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import test_codex_workspace_authoring as H  # noqa: E402
import test_personal_file_tools as P  # noqa: E402
from sherpa import agents, mcp_server, store, tool_dispatch, tool_names  # noqa: E402
from sherpa.providers.codex import provider as codex_provider  # noqa: E402

_OLLAMA = "http://localhost:11434"
_BARE = tool_names._BARE


def test_paths_message_and_history_keep_their_tool_like_words(monkeypatch):
    monkeypatch.setattr(codex_provider, "_kb_hint_abs", lambda w, layout_hint=True: "/data/read_doc/project")
    monkeypatch.setattr("sherpa.worlds.derived_rag_dir", lambda w: "/data/list_docs/rag")
    monkeypatch.setattr("sherpa.worlds.derived_md_dir", lambda w: "/data/ask_user/md")
    p = agents.CodexProvider(ollama_base_url=_OLLAMA)
    p._history = [{"role": "user", "content": "read_doc を使って"}]
    msg = "read_doc の使い方は?"
    for text in (p._prompt_mcp(msg, "qa", "v1"), p._prompt_plain(msg, "qa", "v1")):
        assert "/data/read_doc/project" in text and msg in text and "read_doc を使って" in text
    assert "/data/list_docs/rag" in p._prompt_plain(msg, "qa", "v1")
    assert "/data/ask_user/md" in p._prompt_plain(msg, "qa", "v1")
    assert "mcp__sherpa.graph_neighbors" in p._prompt_plain(msg, "qa", "v1")


def test_personal_only_ollama_turn_writes_prefixed_names_in_agents_md_and_prompt(tmp_path, monkeypatch):
    files = tmp_path / "users" / "po1" / "workspace" / "files"
    files.mkdir(parents=True)
    (files / "メモ.txt").write_text("x\n", encoding="utf-8")
    monkeypatch.setattr(store, "live_workspace_rel_paths", lambda uid: {"メモ.txt"} if uid == "po1" else set())
    log = tmp_path / "seen.json"
    H._install_codex(tmp_path, monkeypatch, P._launch_recorder(log, "メモにあります。\n"))
    list(agents.CodexProvider(ollama_base_url=_OLLAMA, model="qwen3.5:9b").run(P._personal_only_ctx("po1", personal=True)))
    seen = json.loads(log.read_text())
    assert "mcp__sherpa.personal_search" in seen["agents_md"] and "mcp__sherpa.personal_search" in seen["prompt"]
    for text in (seen["agents_md"], seen["prompt"]):
        assert not _BARE.search(text), _BARE.search(text).group(0)
    assert "メモ.txt" in seen["prompt"]


def _call(name, args):
    res = mcp_server._handle_tool_call(1, {"name": name, "arguments": args})["result"]
    return json.loads(res["content"][0]["text"]), res["isError"]


def test_unknown_argument_is_refused_before_ask_user_runs(monkeypatch):
    before = mcp_server._ctx().ask_state["count"]
    body, err = _call("ask_user", {"question": "q", "bogus": 1})
    assert err and body["error"] == "unknown_argument" and mcp_server._ctx().ask_state["count"] == before


def test_run_tool_ahead_does_not_run_a_tool_with_an_unknown_argument(monkeypatch):
    monkeypatch.setattr(tool_dispatch, "run_tool", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran")))
    params = {"name": "pdf_page_ocr", "arguments": {"doc_id": "a.pdf", "page": 1, "bogus": 1}}
    assert mcp_server.run_tool_ahead(params, 1e12, lambda: False) is None


def test_item_is_refused_by_every_tool(monkeypatch):
    before = mcp_server._ctx().ask_state["count"]
    body, err = _call("ask_user", {"prompt": "q", "mode": "single", "options": [], "item": "i1"})
    assert err and body["error"] == "unknown_argument" and body["arguments"] == ["item"]
    assert mcp_server._ctx().ask_state["count"] == before
    assert mcp_server._unknown_arguments("glob_search", {"pattern": "*", "item": "i1"}) == ["item"]


def test_parent_side_ask_capture_ignores_an_ask_user_the_server_refuses():
    from sherpa.providers.codex import mcp as codex_mcp
    good = {"tool": "ask_user", "arguments": {"prompt": "どちら?", "mode": "single",
                                              "options": [{"label": "a"}, {"label": "b"}]}}
    assert codex_mcp._codex_ask_question(good)
    assert codex_mcp._codex_ask_question({**good, "arguments": {**good["arguments"], "bogus": 1}}) is None
    assert codex_mcp._codex_ask_question({**good, "arguments": {**good["arguments"], "item": "i1"}}) is None


def test_unknown_keys_inside_array_objects_are_refused_on_both_sides():
    from sherpa.providers.codex import mcp as codex_mcp
    args = {"prompt": "どちら?", "mode": "single", "options": [{"label": "A"}, {"lable": "B"}]}
    before = mcp_server._ctx().ask_state["count"]
    body, err = _call("ask_user", args)
    assert err and body["error"] == "unknown_argument" and body["arguments"] == ["options[].lable"]
    assert mcp_server._ctx().ask_state["count"] == before
    assert codex_mcp._codex_ask_question({"tool": "ask_user", "arguments": args}) is None
    ok = {**args, "options": [{"label": "A", "id": "a", "description": "d"}, {"label": "B"}]}
    assert codex_mcp._codex_ask_question({"tool": "ask_user", "arguments": ok})
