"""回答の依頼文・AGENTS.md・スキルの文面が、実在しないフォルダ（md/・src/）を案内しない。"""
from __future__ import annotations

import os
import re
from pathlib import Path

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
from sherpa import agents, codex_agents_md   # noqa: E402

_GHOST = re.compile(r"(?:^|[\s`（(/])(?:md|src)/")


def _missing_folder(text, root=Path(__file__).resolve().parents[2]):
    """配置先自体の src/・md/ を除き、そこから下の案内を検査する。"""
    return _GHOST.search(text.replace(f"{root}/", "<root>/"))


def test_checkout_name_is_not_a_missing_folder():
    root = Path("/tmp/src/md")
    assert not _missing_folder(f"原本（{root}/fixtures/corpus/v1）", root)
    for name in ("src", "md"):
        assert _missing_folder(f"{root}/fixtures/corpus/v1/{name}/a", root)
        assert _missing_folder(f"参照先: {name}/", root)


def _agents_md_variants(tmp_path):
    for i, kw in enumerate((
        {}, {"direct_read": False}, {"direct_read": False, "layer": "docs"},
        {"output_schema": True, "output_schema_v2": True},
        {"output_schema": True, "output_schema_v2": True, "ledger_style": "plan_main"},
    )):
        d = tmp_path / f"v{i}"
        d.mkdir()
        codex_agents_md.write_agents_md(d, **kw)
        yield (d / "AGENTS.md").read_text(encoding="utf-8")


def test_prompt_does_not_point_at_missing_md_or_src_folders():
    for p in (agents.CodexProvider(), agents.CodexProvider(ollama_base_url="http://localhost:11434")):
        for text in (p._prompt_mcp("質問", "qa", "v1"), p._prompt_plain("質問", "qa", "v1")):
            match = _missing_folder(text)
            assert not match, match.group(0)
    # 案内したパスは実在する
    text = agents.CodexProvider()._prompt_mcp("質問", "qa", "v1")
    for m in re.finditer(r"/[^\s、）（)`]*fixtures/corpus/v1", text):
        assert Path(m.group(0)).is_dir()


def test_agents_md_does_not_point_at_missing_src_folder(tmp_path):
    for text in _agents_md_variants(tmp_path):
        match = _missing_folder(text)
        assert not match, match.group(0)


def test_investigate_skills_do_not_point_at_missing_src_folder():
    base = Path(agents.__file__).resolve().parent / "skills_base"
    for f in base.glob("*/SKILL.md"):
        assert not _GHOST.search(f.read_text(encoding="utf-8")), f
