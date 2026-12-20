"""回答の最初の往復で Sherpa が Codex へ渡す固定の入力（基本の指示・AGENTS.md・依頼文・Sherpa の道具の定義）の大きさに天井を置く。
構成（Codex(OpenAI)・Codex(Ollama)）ごとに、偽の台帳（全種類の資料がある範囲＝道具が全部出る）で数える。増えたら落ちる。
"""
from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

from sherpa import agents, codex_agents_md, codex_skills, mcp_context, mcp_server, tool_names  # noqa: E402
from sherpa.providers.codex import fixed_input  # noqa: E402

_OLLAMA = "http://localhost:11434"
_ALL_KINDS = ["a/x.xlsx", "a/x.docx", "a/x.pptx", "a/x.pdf", "a/x.cbl"]
# 天井（文字数）。測定値に約 5% の余裕。上げるときは増えた部品と理由を決めてから。
_CEILING = {"openai": 29_600, "ollama": 25_000}   # ローカルは索引を含め約23,550文字


def _fixed_input_chars(tmp_path, monkeypatch, ollama: bool) -> dict:
    monkeypatch.setattr(mcp_server.es_base, "available", lambda *a, **k: True)
    monkeypatch.setattr(mcp_server.store, "list_document_names", lambda world: _ALL_KINDS)
    index = codex_skills.deploy_skills(tmp_path, "sample", tmp_path / "users", ollama=ollama, authoring_skills=False)
    codex_agents_md.write_agents_md(tmp_path, skill_index=index, output_schema=True, output_schema_v2=True, ledger_style="plan_main",
                                    image_input=not ollama, ollama=ollama)
    prov = agents.CodexProvider(ollama_base_url=_OLLAMA, model="qwen3.5:9b") if ollama else agents.CodexProvider()
    env = {"SHERPA_MCP_TOOLSET": "plan", "SHERPA_MCP_WORLD": "v1", **tool_names.mcp_env(ollama)}
    with mcp_context.use(mcp_context.McpContext(env)):
        defs = mcp_server._tool_defs()
    return {"base": len(fixed_input.BASE_INSTRUCTIONS_PATH.read_text(encoding="utf-8")),
            "agents_md": len((tmp_path / "AGENTS.md").read_text(encoding="utf-8")),
            "prompt": len(prov._prompt_mcp("税率を変えたら夜間バッチに影響する？", "impact", "v1")),
            "tools": len(json.dumps(defs, ensure_ascii=False, separators=(",", ":")))}


@pytest.mark.parametrize("construct", sorted(_CEILING))
def test_fixed_input_stays_under_ceiling(tmp_path, monkeypatch, construct):
    parts = _fixed_input_chars(tmp_path, monkeypatch, construct == "ollama")
    assert sum(parts.values()) <= _CEILING[construct], parts


def test_reader_tools_follow_the_kinds_in_scope(monkeypatch):
    """範囲に無い種類の読取の道具は出さない。台帳を読めないときは全部出す。"""
    monkeypatch.setattr(mcp_server.es_base, "available", lambda *a, **k: True)
    names = ["sys/src/a.cbl", "sys/doc/b.pdf", "other/c.xlsx"]
    monkeypatch.setattr(mcp_server.store, "list_document_names", lambda world: names)
    with mcp_context.use(mcp_context.McpContext({"SHERPA_MCP_WORLD": "v1", "SHERPA_MCP_SCOPE": "sys"})):
        shown = {d["name"] for d in mcp_server._tool_defs()}
    assert "pdf_pages" in shown and "file_head" in shown
    assert not shown & {"xlsx_sheets", "xlsx_range", "docx_paragraphs", "pptx_slides"}

    def _fail(world):
        raise RuntimeError("db down")
    monkeypatch.setattr(mcp_server.store, "list_document_names", _fail)
    with mcp_context.use(mcp_context.McpContext({"SHERPA_MCP_WORLD": "v1", "SHERPA_MCP_SCOPE": "sys"})):
        assert {"xlsx_range", "docx_paragraphs", "pptx_slides"} <= {d["name"] for d in mcp_server._tool_defs()}


def test_the_fixed_input_settings_reach_codex_with_and_without_the_sandbox(tmp_path, monkeypatch):
    """固定の入力の設定は、サンドボックスありは config.toml、無し（`SHERPA_CODEX_SANDBOX=0`）は `-c` 引数で同じ中身が渡る。"""
    import test_codex_workspace_authoring as H
    want = ("model_instructions_file", "include_environment_context = false", "skills.bundled.enabled = false",
            "goals = false")
    cfg = H._cfg(tmp_path)
    assert all(w in cfg for w in want)
    log = tmp_path / "argv.log"
    H._install_codex(tmp_path, monkeypatch, H._ARGV_LOG_CODEX.replace("{log}", str(log)), sandbox="0")
    list(agents.CodexProvider().run(H._ctx("fixed-input-nosandbox-u1")))
    argv = H._argv_calls(log)[0]
    c_args = {argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "-c"}
    assert {"include_environment_context=false", "skills.bundled.enabled=false", "features.goals=false"} <= c_args
    assert f'model_instructions_file="{fixed_input.BASE_INSTRUCTIONS_PATH}"' in c_args
