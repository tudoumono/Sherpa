"""Codex への指示: 続きが取れる打ち切りと取れない打ち切りの書き分け。"""
from __future__ import annotations

import os

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
from sherpa import agents, codex_agents_md   # noqa: E402

_PAGED = ("graph_neighbors", "folders_truncated")


def test_paged_tools_are_not_listed_as_having_no_way_to_continue(tmp_path):
    prompt = agents.CodexProvider()._prompt_mcp("影響は?", "troubleshoot", "v1")
    d = tmp_path / "authoring"
    d.mkdir()
    codex_agents_md.write_agents_md(d)
    md = (d / "AGENTS.md").read_text(encoding="utf-8")
    for text in (prompt, md):
        head, _, tail = text.partition("取得する手段が無い打ち切り")
        no_continue = tail.split("。")[0]
        assert not any(name in no_continue for name in _PAGED)
        assert "es_search" in no_continue
        assert "next_offset" in text and all(name in text for name in _PAGED)


def test_ollama_prompts_name_tools_with_namespace():
    """Codex(Ollama) のプロンプトだけが道具を名前空間つきの名前で呼ぶよう伝え、Codex(OpenAI) には入らない。"""
    def prompts(p):
        return (p._prompt_mcp("質問", "qa", "v1"), p._prompt_plain("質問", "qa", "v1"),
                p._prompt_personal("質問"))
    assert all("`mcp__sherpa.list_docs`" in t
               for t in prompts(agents.CodexProvider(ollama_base_url="http://localhost:11434")))
    assert not any("mcp__sherpa" in t for t in prompts(agents.CodexProvider()))
