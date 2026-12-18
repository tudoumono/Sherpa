"""Sherpa の道具の名前は、Codex(Ollama) では `mcp__sherpa.<名前>`・Codex(OpenAI) では素の名前で、生成した文面すべてで揃う。"""
from __future__ import annotations

import os
import re

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

from sherpa import agents, codex_agents_md, codex_skills, mcp_context, mcp_server, tool_names  # noqa: E402

_OLLAMA = "http://localhost:11434"
_BARE = re.compile(r"(?<![\w.])(" + "|".join(sorted(tool_names.PUBLISHED_TOOLS, key=len, reverse=True))
                   + r")(?!\w|\.\w)")


def _enumerate_tool_defs(monkeypatch, environ_extra=None):
    names, defs = set(), []
    monkeypatch.setattr(mcp_server.es_base, "available", lambda *a, **k: True)
    for toolset in ("", "plain", "plan", "personal"):
        for layer in ("", "docs", "code", "both"):
            for ask in ("", "1"):
                env = {"SHERPA_MCP_TOOLSET": toolset, "SHERPA_MCP_LAYER": layer, "SHERPA_MCP_ASK_DISABLED": ask,
                       "SHERPA_MCP_PERSONAL_INDEX": "/x", "SHERPA_MCP_PERSONAL_DIR": "/y", **(environ_extra or {})}
                with mcp_context.use(mcp_context.McpContext(env)):
                    for d in mcp_server._tool_defs():
                        names.add(d["name"])
                        defs.append(d)
    return names, defs


def _descriptions(node):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "description" and isinstance(v, str):
                yield v
            else:
                yield from _descriptions(v)
    elif isinstance(node, list):
        for v in node:
            yield from _descriptions(v)


def test_tool_ref_and_qualify():
    assert tool_names.tool_ref("read_doc", True) == "mcp__sherpa.read_doc"
    assert tool_names.tool_ref("read_doc", False) == "read_doc"
    text = "`read_doc` と read_around・x_read_doc・file_head.py・mcp__sherpa.list_docs"
    out = tool_names.qualify_tool_names(text, True)
    assert out == "`mcp__sherpa.read_doc` と mcp__sherpa.read_around・x_read_doc・file_head.py・mcp__sherpa.list_docs"
    assert tool_names.qualify_tool_names(out, True) == out and tool_names.qualify_tool_names(text, False) == text


def test_name_list_covers_every_published_tool(monkeypatch):
    names, _ = _enumerate_tool_defs(monkeypatch)
    assert names <= set(tool_names.PUBLISHED_TOOLS), names - set(tool_names.PUBLISHED_TOOLS)


def test_tool_descriptions_use_prefixed_names_only_for_ollama(monkeypatch):
    _, plain = _enumerate_tool_defs(monkeypatch)
    _, prefixed = _enumerate_tool_defs(monkeypatch, {tool_names.MCP_ENV: "1"})
    assert any(_BARE.search(d["description"]) for d in plain)
    assert not any("mcp__sherpa" in d["description"] for d in plain)
    assert prefixed and all(not _BARE.search(t) for d in prefixed for t in _descriptions(d))
    assert any("mcp__sherpa." in d["description"] for d in prefixed)


def _prompts(p):
    return [p._prompt_mcp("質問", "qa", "v1"), p._prompt_plain("質問", "qa", "v1"), p._prompt_personal("質問")]


def test_prompts_use_prefixed_names_only_for_ollama_and_keep_the_user_message():
    for text in _prompts(agents.CodexProvider(ollama_base_url=_OLLAMA)):
        assert not _BARE.search(text), _BARE.search(text).group(0)
    assert not any("mcp__sherpa" in t for t in _prompts(agents.CodexProvider()))
    msg = "read_doc の使い方は?"
    assert msg in agents.CodexProvider(ollama_base_url=_OLLAMA)._prompt_mcp(msg, "qa", "v1")
    # 一部の道具にだけ付く案内の一文は無い（全部の名前を同じ形で書くので要らない）
    assert not hasattr(agents.CodexProvider(), "_tool_name_note")


def test_agents_md_uses_prefixed_names_only_for_ollama(tmp_path):
    variants = ({}, {"direct_read": False, "layer": "docs"}, {"plain": True}, {"plain": True, "personal_only": True},
                {"output_schema": True, "output_schema_v2": True, "personal_tools": True},
                {"output_schema": True, "output_schema_v2": True, "ledger_style": "plan_main"})
    for i, kw in enumerate(variants):
        for ollama in (True, False):
            d = tmp_path / f"{i}-{ollama}"
            d.mkdir()
            codex_agents_md.write_agents_md(d, ollama=ollama, **kw)
            text = (d / "AGENTS.md").read_text(encoding="utf-8")
            assert (not _BARE.search(text)) if ollama else ("mcp__sherpa" not in text), (kw, ollama)


def test_skills_use_prefixed_names_only_for_ollama(tmp_path):
    for ollama in (True, False):
        codex_skills.deploy_skills(tmp_path / str(ollama), "u1", tmp_path / "users", ollama=ollama)
        texts = [p.read_text(encoding="utf-8") for p in (tmp_path / str(ollama)).rglob("*.md")]
        assert texts
        for t in texts:
            assert (not _BARE.search(t)) if ollama else ("mcp__sherpa" not in t)
