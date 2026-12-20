"""選択した接続先・モデルと実際に組み立てた調査指示の組み合わせ。"""
import pytest

from sherpa import agents, codex_agents_md
from sherpa.providers.codex import prompt_profile


@pytest.mark.parametrize("model,endpoint,local,expected", [
    ("gpt-6", "openai", False, "gpt6"),
    ("gpt-6.3-mini", "openai", False, "gpt6"),
    ("gpt-60", "openai", False, "general"),
    ("gpt-5.4", "openai", False, "general"),
    ("gpt-6.3", "azure", False, "general"),
    ("gpt-6.3", "custom", False, "general"),
    ("cloud-qa", "azure", False, "gpt6"),
    ("cloud-qa2", "azure", False, "general"),
    ("cloud-qa", "azure", True, "local"),
])
def test_selection(monkeypatch, model, endpoint, local, expected):
    monkeypatch.setenv(prompt_profile.ENV_MODELS, "cloud-dev, cloud-qa ")
    assert prompt_profile.select_profile(
        model, ollama=local, settings={"openai_endpoint_kind": endpoint}) == expected


@pytest.mark.parametrize("local", [True, False])
def test_investigation_contract(tmp_path, local):
    provider = agents.CodexProvider(model="gpt-6.2", system_settings={},
                                    ollama_base_url="http://localhost:11434" if local else None)
    provider.system_prompt = "【今回の作業指示】\n独自の作業"
    question = "graph_neighbors で呼出元を確認"
    prompt = provider._prompt_mcp(question, "impact", "v1", with_history=False)
    assert ("結論を左右する例外" in prompt) == (not local)
    assert ("2. 候補の本文を開き" in prompt) == local
    assert ("前回からの差分" in prompt) == (not local)
    if local:
        assert "mcp__sherpa.ripgrep_search" in prompt and "mcp__sherpa.read_around" in prompt
    else:
        for cue in ("条件ごとの動き", "症状に至る仕組み", "直接・間接", "次の行動", "表と本文の重複"):
            assert cue in prompt
        assert "調査順" in prompt and "検索手段" in prompt
        assert "冒頭で問いに直接答え" in prompt and "指定形式を優先" in prompt
        assert "求められた全項目と未確認点" in prompt and "境界の等号" in prompt
    assert "独自の作業" in prompt and prompt.endswith(question)
    assert "原本" in prompt and "graph_impact" in prompt
    codex_agents_md.write_agents_md(tmp_path, output_schema=True, output_schema_v2=True,
                                    ledger_style="plan_main", ollama=local, late_schema=local)
    rules = (tmp_path / "AGENTS.md").read_text()
    for required in ("原本", "ソース", "## 分かったこと", "## 見直し", "未着手・未確認", "要: source",
                     "新しい観点", "根拠の種類", "単純な用語", "反証", "運用条件"):
        assert required in rules
    for layer, forbidden in (("docs", "ソースの確認は省かない"), ("code", "設計書・資料を中心に")):
        limited = provider._prompt_mcp(question, "qa", "v1", direct_read=False, layer=layer, doc_focus=True)
        assert forbidden not in limited and "両方で確かめ" not in limited
        assert "資料の本文は MCP" in limited and "graph_impact" not in limited
