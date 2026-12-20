"""ターンの設定から MCP の tools/list まで。外部の検索や推論は使わない。"""
import copy
import json
from itertools import product
from types import SimpleNamespace

import pytest

from sherpa import agents, image_input, mcp_context, mcp_guidance, mcp_server, tool_names
from sherpa.providers.codex import codex_cli
from sherpa.store import mcp_keys


def _tools(env):
    with mcp_context.use(mcp_context.McpContext(env)):
        response = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        return {d["name"]: d for d in response["result"]["tools"]}


def test_provider_to_mcp(monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_server.es_base, "available", lambda: True)
    monkeypatch.setenv("SHERPA_CODEX_GPT6_MODELS", "deploy-a")
    ctx = SimpleNamespace(scope_meta={}, conversation_id=None)
    st = SimpleNamespace(_plain=False, _tmp=str(tmp_path), _ledger_style="plan_main", turn_uid="test")
    for model, endpoint, local, expected in [
        ("gpt-5.4", "openai", False, "言い回し"),
        ("gpt-6.2", "openai", False, "反例"),
        ("deploy-a", "azure", False, "反例"),
        ("deploy-a", "azure", True, "業務語"),
        ("deploy-b", "azure", False, "言い回し"),
    ]:
        provider = agents.CodexProvider(model=model, system_settings={"openai_endpoint_kind": endpoint},
                                        ollama_base_url="http://localhost:11434" if local else None)
        env = mcp_keys.context_from_env(codex_cli._launch_mcp_env(provider, ctx, st))
        assert model not in env.values()
        assert expected in _tools(env)["es_search"]["description"]


def _shape(node):
    if isinstance(node, dict):
        return {k: _shape(v) for k, v in node.items() if k != "description"}
    if isinstance(node, list):
        return [_shape(v) for v in node]
    return node


def test_profiles_preserve_contract_and_only_reference_visible_tools(monkeypatch):
    monkeypatch.setattr(mcp_server.es_base, "available", lambda: True)
    before = copy.deepcopy(_tools({}))
    covered = set()
    for layer, images, ask, es, kind in product(("", "code", "docs"), (True, False), (True, False),
                                                (True, False), ("plan", "plain", "personal")):
        monkeypatch.setattr(mcp_server.es_base, "available", lambda: es)
        env = {"SHERPA_MCP_LAYER": layer, "SHERPA_MCP_TOOLSET": kind,
               "SHERPA_MCP_ASK_DISABLED": "0" if ask else "1", image_input.MCP_ENV: "1" if images else "0",
               "SHERPA_MCP_PERSONAL_INDEX": "fake-index", "SHERPA_MCP_PERSONAL_DIR": "fake-dir"}
        base = _tools(env)
        covered.update(base)
        for extra in ({}, {mcp_guidance.PROFILE_ENV: "gpt6"}, tool_names.mcp_env(True)):
            tools = _tools({**env, **extra})
            assert _shape(tools) == _shape(base)
            assert list(tools) == list(base)
            text = json.dumps(tools, ensure_ascii=False)
            assert "ocr.open" not in text
            for missing in set(tool_names.PUBLISHED_TOOLS) - tools.keys():
                assert missing not in text, (missing, layer, kind)
        if kind == "plan":
            assert ("es_search" in base) == (layer != "code" and es)
            assert ("name_lookup" in base) == (layer != "docs")
    assert covered == set(tool_names.PUBLISHED_TOOLS)
    monkeypatch.setattr(mcp_server.es_base, "available", lambda: True)
    assert _tools({}) == before


@pytest.mark.parametrize("layer,name", [("code", "es_search"), ("docs", "name_lookup")])
def test_unavailable_call_cannot_bypass_list(monkeypatch, layer, name):
    monkeypatch.setattr(mcp_server.tool_dispatch, "run_tool", lambda *a, **kw: pytest.fail("unexpected call"))
    with mcp_context.use(mcp_context.McpContext({"SHERPA_MCP_LAYER": layer})):
        answer = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                    "params": {"name": name, "arguments": {}}})
        assert answer["result"]["isError"]


def test_small_toolset_still_keeps_verification_and_continuation(monkeypatch):
    monkeypatch.setattr(mcp_server.es_base, "available", lambda: True)
    for profile in ({mcp_guidance.PROFILE_ENV: "gpt6"}, tool_names.mcp_env(True)):
        tools = _tools(profile)
        size = len(json.dumps(list(tools.values()), ensure_ascii=False, separators=(",", ":")))
        assert len(tools) == 24 and size < 16_000
        for tool, terms in {
            "es_search": ("ソースは対象外", "原本", "degrade_reason", "規程"),
            "graph_impact": ("evidence_limit", "flow_candidates", "conditional", "transfer.next_offset", "generation"),
            "graph_neighbors": ("unverified", "原本", "DOCUMENTS"),
            "read_doc": ("next_char", "start_char"),
            "pptx_slides": ("ノート", "unread_shapes", "pages_remaining"),
            "pdf_pages": ("next_text_offset", "text_offset"),
            "xlsx_range": ("next_range", "next_cols_range"),
        }.items():
            for term in terms:
                assert term in tools[tool]["description"], (tool, term)


def test_graph_impact_describes_exploration_separately_from_transfer(monkeypatch):
    monkeypatch.setattr(mcp_server.es_base, "available", lambda: False)
    for profile in ({}, {mcp_guidance.PROFILE_ENV: "gpt6"}, tool_names.mcp_env(True)):
        desc = _tools(profile)["graph_impact"]["description"]
        assert "coverage.exploration" not in desc
        for field in ("exploration.complete", "transfer.complete", "transfer.next_offset", "transfer.other_parts"):
            assert field in desc
