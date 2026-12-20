"""ローカル調査の入口と、回答の整形を後に回すときの指示。"""
import _codex_workspace_authoring as helper
import pytest

from sherpa import agents, codex_agents_md, codex_skills


@pytest.mark.parametrize("lens", ["investigate", "author"])
def test_local_mcp_selects_from_deployed_skills_before_search(tmp_path, lens):
    local = agents.CodexProvider(ollama_base_url="http://localhost:11434", system_settings={})
    cloud = agents.CodexProvider(model="gpt-6.2", system_settings={})
    request = ("変更の影響を一覧にして", lens, "v1")
    command = "cat .agents/skills/<名前>/SKILL.md"
    author = lens == "author"
    for other in (cloud._prompt_mcp(*request), local._prompt_plain(*request),
                  local._prompt_personal(request[0], lens=lens)):
        assert command not in other and "cat .agents/skill-index.md" not in other
        assert (".agents/skill-index.md" in other) == author

    prompt = local._prompt_mcp(*request)
    search = min(prompt.index(tool) for tool in ("mcp__sherpa.list_docs", "mcp__sherpa.ripgrep_search"))
    entry = prompt[:search]
    assert "一覧" in entry and "選" in entry and command in entry

    index = codex_skills.deploy_skills(tmp_path, "u1", tmp_path / "users", ollama=True, authoring_skills=author)
    codex_agents_md.write_agents_md(tmp_path, ollama=True, authoring_request=author, skill_index=index)
    rules = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert ".agents/skill-index.md" not in prompt + rules
    files = sorted((tmp_path / ".agents/skills").glob("*/SKILL.md"))
    assert index == tuple(codex_skills.skill_index_entry(path.parent) for path in files)
    assert "investigate-impact" in rules
    assert ("- xlsx — " in rules) == author
    for line, path in zip(index, files, strict=True):
        assert rules.count(line) == 1
        body = path.read_text(encoding="utf-8").split("---\n", 2)[2]
        assert body.strip() not in prompt + rules


def test_local_codex_receives_only_unreplaced_standard_skills(tmp_path, monkeypatch):
    monkeypatch.setenv("SHERPA_USE_FIXTURES", "1")
    for name in ("investigate-compare", "my-tool"):
        skill = tmp_path / "users" / "u1" / "workspace" / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: 個人の用途\n---\n個人の手順", encoding="utf-8")
    seen = tmp_path / "seen.md"
    body = (helper._PY + "import shutil\n"
            f"shutil.copyfile('AGENTS.md', {str(seen)!r})\n" + helper._msg("確認しました。"))
    local = agents.CodexProvider(ollama_base_url="http://localhost:11434", system_settings={})
    helper._run_fake(tmp_path, monkeypatch, body, "u1", lens="author", sandbox="1", prov=local)
    rules = seen.read_text(encoding="utf-8")
    assert "- investigate-impact — " in rules and "- xlsx — " in rules
    for excluded in ("investigate-compare", "my-tool", "個人の用途", "個人の手順"):
        assert excluded not in rules


def test_local_late_schema_keeps_investigation_rules_without_format_details(tmp_path):
    for late in (False, True):
        codex_agents_md.write_agents_md(tmp_path, ollama=True, image_input=False, output_schema=True,
                                        output_schema_v2=True, ledger_style="plan_main", late_schema=late)
        rules = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
        for required in ("原本", "反証", "./.tmp/investigation/plan.md", "## 見直し", "秘匿"):
            assert required in rules
        for field in ("evidence_refs", "reason_code"):
            assert (field in rules) == (not late)


@pytest.mark.parametrize("layer", ["code", "docs", None])
def test_deferred_evidence_rules_respect_the_scope(layer):
    rules = codex_agents_md.deferred_schema_instructions(True, layer)
    vocabulary = rules.split("種別は ", 1)[1].split(" から選", 1)[0]
    assert ("`source`" in vocabulary) == (layer != "docs")
    assert ("`spec_doc`" in vocabulary) == (layer != "code")
    assert ("`reconciliation` は空配列" in rules) == (layer is not None)
    assert "同じ応答内で続けて調査" not in rules and "回答全体を書く" not in rules


def test_local_author_instructions_stay_small_with_delayed_schema(tmp_path):
    index = codex_skills.deploy_skills(tmp_path, "u1", tmp_path / "users", ollama=True)
    codex_agents_md.write_agents_md(tmp_path, ollama=True, output_schema=True, output_schema_v2=True,
                                    ledger_style="plan_main", late_schema=True, authoring_request=True, skill_index=index)
    rules = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "- xlsx — " in rules
    assert len(rules) <= 6400
    for term in ("反証", "原画像", "設計書と実装", "規程", "障害報告", "## 見直し", "未着手・未確認"):
        assert term in rules


@pytest.mark.parametrize("local,plain,personal", [(False, False, False), (True, True, False), (True, True, True)])
def test_other_indexes_do_not_force_next_step(tmp_path, local, plain, personal):
    entries = codex_skills.deploy_skills(tmp_path, "u1", tmp_path / "users", ollama=local,
                                         skip_prefix="investigate-" if plain else None)
    index = (tmp_path / ".agents/skill-index.md").read_text(encoding="utf-8")
    assert "次の操作" not in index
    codex_agents_md.write_agents_md(tmp_path, ollama=local, plain=plain, personal_only=personal,
                                    authoring_request=True, skill_index=entries)
    rules = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert entries and all(line not in rules for line in entries)


def test_builtin_index_does_not_direct_model_to_personal_powerpoint(tmp_path):
    personal = tmp_path / "users/u1/workspace/skills/pptx"
    personal.mkdir(parents=True)
    (personal / "SKILL.md").write_text("個人の作成手順", encoding="utf-8")
    index = codex_skills.deploy_skills(tmp_path, "u1", tmp_path / "users", ollama=True)
    codex_agents_md.write_agents_md(tmp_path, ollama=True, authoring_request=True, skill_index=index)
    rules = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "- marp — " in rules and "- pptx — " not in rules
    assert "pptx スキルを使う" not in rules and "個人の作成手順" not in rules
    assert "python-pptx" in rules and "本文編集はできない" in rules
