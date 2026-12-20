"""P1-b（Codex 強化計画 Phase1・自作 Office スキル3本＋配備機構）単体テスト。

§5c 決定＝案A′（ベース＋個人オーバーレイ）: authoring/.agents/skills を毎回作り直し、
base（sherpa/skills_base/）→ 個人（users/{uid}/workspace/skills/）の順で配備し、同名は個人が置換する。
symlink は一切追従しない（fail-closed）。台帳スナップショット（Codex 新規ファイル検出）は
`.agents` 配下を除外し、配備したスキルが誤って personal_workspace_files に登録されないようにする。
"""
from __future__ import annotations

import os
import pathlib
import re
import tempfile

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
from sherpa import codex_skills as S  # noqa: E402
from sherpa import tool_names  # noqa: E402

_INVESTIGATE_SKILLS = {
    "investigate-data-flow": ("項目", ("flow_candidates", "MOVE", "ASSIGN TO", "DSN", "代入", "同名", "未確認")),
    "investigate-review": ("レビュー", ("規約", "改善", "障害", "根拠")),
    "investigate-test-design": ("試験", ("境界値", "現行", "期待結果", "実行")),
    "investigate-data-analysis": ("突合", ("母集団", "重複", "先頭ゼロ", "未取得")),
    "investigate-list": ("件数", ("list_docs", "folder_tree", "count", "next_offset", "folders_truncated", "母集団",
                              "ledger_at", "after_ingest_truncated", "kind_unknown_dropped")),
    "investigate-spec": ("仕様", ("識別子", "例外", "注記", "分母", "設計書", "実装", "xlsx_range",
                              "docx_paragraphs", "pptx_slides", "notes", "pdf_pages", "未取得")),
    "investigate-impact": ("影響", ("graph_resolve", "canonical_id", "graph_impact", "COPIES", "DOCUMENTS",
                                  "レコード配置", "実行文", "conditional", "EXEC PGM", "read_around", "route", "edges",
                                  "edges_omitted", "sources_overflow_count", "代表経路",
                                  "unverified", "SQL", "動的", "exploration.complete", "transfer.complete",
                                  "transfer.next_offset", "transfer.other_parts", "generation")),
    "investigate-cause": ("原因", ("仮説", "反証", "呼び出し元", "設定", "障害報告", "運用条件",
                                 "name_lookup", "上書き", "直接原因")),
    "investigate-compare": ("比較", ("compare_documents", "against_periods", "same_file", "deleted",
                                   "period_state", "latest_compare", "diff_omitted", "notices",
                                   "undeclared_absent", "withheld", "挿入", "旧値", "新値")),
}


def _mk(d: pathlib.Path) -> pathlib.Path:
    d.mkdir(parents=True, exist_ok=True)
    return d


# ===== 3本のベーススキルが実在し、frontmatter/用途前置きを満たす =====

def test_base_skills_exist_with_frontmatter():
    for name in ("xlsx", "docx", "pptx"):
        p = S.BASE_SKILLS_DIR / name / "SKILL.md"
        assert p.is_file(), f"{name}/SKILL.md が無い"
        txt = p.read_text(encoding="utf-8")
        assert txt.startswith("---\n"), f"{name}/SKILL.md に frontmatter が無い"
        assert "name:" in txt.splitlines()[1], f"{name}/SKILL.md の frontmatter に name が無い"
        assert any(l.startswith("description:") for l in txt.splitlines()[:5]), \
            f"{name}/SKILL.md の frontmatter に description が無い"


def test_base_skills_mention_correct_library_and_common_rules():
    libs = {"xlsx": "openpyxl", "docx": "python-docx", "pptx": "python-pptx"}
    for name, lib in libs.items():
        txt = (S.BASE_SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8")
        assert lib in txt, f"{name}/SKILL.md に {lib} の言及が無い"
        # 共通ルール（カレントディレクトリ直下・日本語ファイル名・ネットワーク不可・完了報告）。
        for phrase in ("カレントディレクトリ", "authoring 直下", "ネットワーク", "報告する"):
            assert phrase in txt, f"{name}/SKILL.md に共通ルール文言が無い: {phrase!r}"


# ===== 調査スキルの選択条件と配備内容 =====

def test_investigate_skills_identify_their_use_in_frontmatter():
    for name, (intent, _) in _INVESTIGATE_SKILLS.items():
        text = (S.BASE_SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8")
        start, header, body = text.split("---\n", 2)
        assert not start and body.strip(), name
        assert f"name: {name}" in header.splitlines()
        desc = next(line for line in header.splitlines() if line.startswith("description: "))
        assert intent in desc, name


def test_investigate_skills_keep_specialist_checks_without_fixed_stops():
    for name, (_, checks) in _INVESTIGATE_SKILLS.items():
        body = (S.BASE_SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8").split("---\n", 2)[2]
        assert "coverage.exploration.complete" not in body
        assert not re.search(r"[\d一二三四五六七八九]+\s*(?:回|箇所|か所)[^。\n]*(?:検索|精読|見つから|終了|終え)", body), name
        assert "```python" not in body, name
        for check in checks:
            assert check in body, (name, check)


def test_investigate_skills_deploy_with_model_tool_names_and_optional_example(tmp_path):
    for ollama in (False, True):
        S.deploy_skills(tmp_path, "u1", tmp_path / "users", authoring_skills=False, ollama=ollama)
        dest = tmp_path / ".agents" / "skills"
        assert {p.name for p in dest.iterdir()} == set(_INVESTIGATE_SKILLS)
        prefix = "mcp__sherpa." if ollama else ""
        for name in _INVESTIGATE_SKILLS:
            original = (S.BASE_SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8")
            deployed = (dest / name / "SKILL.md").read_text(encoding="utf-8")
            tools = set(re.findall(r"\b[a-z_]+\b", original)) & set(tool_names.PUBLISHED_TOOLS)
            assert tools, name
            for tool in tools:
                assert deployed.count(prefix + tool) == original.count(tool), (name, tool)
            assert deployed.replace(prefix, "") == original
        compare = dest / "investigate-compare"
        example = "references/table.md"
        assert example in (compare / "SKILL.md").read_text(encoding="utf-8")
        assert (compare / example).read_bytes() == (S.BASE_SKILLS_DIR / compare.name / example).read_bytes()


def test_investigate_overlay_does_not_keep_base_example_or_follow_nested_links(tmp_path):
    users = tmp_path / "users"
    personal = _mk(users / "u1" / "workspace" / "skills" / "investigate-compare")
    (personal / "SKILL.md").write_text("personal", encoding="utf-8")
    dest = tmp_path / ".agents" / "skills" / personal.name
    S.deploy_skills(tmp_path, "u1", users)
    assert (dest / "SKILL.md").read_text(encoding="utf-8") == "personal"
    assert not (dest / "references").exists()
    (_mk(personal / "references") / "table.md").symlink_to(tmp_path / "outside")
    S.deploy_skills(tmp_path, "u1", users)
    assert not dest.exists()


# ===== deploy_skills: base 配備・個人オーバーレイ・毎回作り直し =====

def test_deploy_skills_copies_all_three_base_skills():
    with tempfile.TemporaryDirectory() as td:
        authoring = _mk(pathlib.Path(td) / "authoring")
        users_dir = _mk(pathlib.Path(td) / "users")
        S.deploy_skills(authoring, "u1", users_dir)
        dest = authoring / ".agents" / "skills"
        for name in ("xlsx", "docx", "pptx"):
            assert (dest / name / "SKILL.md").is_file(), f"{name} が配備されていない"


def test_deploy_skills_copies_all_base_skills_including_investigate():
    """作成時は調査用と作成用を共に配備する。"""
    with tempfile.TemporaryDirectory() as td:
        authoring = _mk(pathlib.Path(td) / "authoring")
        users_dir = _mk(pathlib.Path(td) / "users")
        S.deploy_skills(authoring, "u1", users_dir)
        dest = authoring / ".agents" / "skills"
        for name in ("xlsx", "docx", "pptx", "marp", "create-diagram", "create-chart", *_INVESTIGATE_SKILLS):
            assert (dest / name / "SKILL.md").is_file(), f"{name} が配備されていない"


def test_deploy_skills_personal_overlay_replaces_same_name():
    with tempfile.TemporaryDirectory() as td:
        authoring = _mk(pathlib.Path(td) / "authoring")
        users_dir = _mk(pathlib.Path(td) / "users")
        personal = _mk(users_dir / "u1" / "workspace" / "skills" / "xlsx")
        (personal / "SKILL.md").write_text("---\nname: my-xlsx\n---\n個人カスタム版\n", encoding="utf-8")
        S.deploy_skills(authoring, "u1", users_dir)
        dest_skill = authoring / ".agents" / "skills" / "xlsx" / "SKILL.md"
        assert dest_skill.is_file()
        assert "個人カスタム版" in dest_skill.read_text(encoding="utf-8"), \
            "同名の個人スキルが base を置換していない"
        # docx/pptx は個人オーバーレイが無いので base のまま。
        assert "python-docx" in (authoring / ".agents" / "skills" / "docx" / "SKILL.md").read_text(encoding="utf-8")


def test_deploy_skills_personal_skill_without_conflict_is_added():
    with tempfile.TemporaryDirectory() as td:
        authoring = _mk(pathlib.Path(td) / "authoring")
        users_dir = _mk(pathlib.Path(td) / "users")
        personal = _mk(users_dir / "u1" / "workspace" / "skills" / "my-tool")
        (personal / "SKILL.md").write_text("---\nname: my-tool\n---\n独自スキル\n", encoding="utf-8")
        S.deploy_skills(authoring, "u1", users_dir)
        assert (authoring / ".agents" / "skills" / "my-tool" / "SKILL.md").is_file()
        assert (authoring / ".agents" / "skills" / "xlsx" / "SKILL.md").is_file()   # base も両立


def test_deploy_skills_no_personal_dir_is_fine():
    """個人スキル未作成（既定）でも base スキルだけが配備されて正常終了する。"""
    with tempfile.TemporaryDirectory() as td:
        authoring = _mk(pathlib.Path(td) / "authoring")
        users_dir = _mk(pathlib.Path(td) / "users")
        S.deploy_skills(authoring, "u1", users_dir)   # 個人 skills/ ディレクトリを一切作らない
        dest = authoring / ".agents" / "skills"
        # 期待は「base スキル一式（marp を含む）と完全一致・余分なし」。base 追加に頑健なよう
        # 期待値は原本ディレクトリから導出する（xlsx/docx/pptx/marp の少なくとも4本を含む）。
        base_names = {p.name for p in S.BASE_SKILLS_DIR.iterdir() if p.is_dir()}
        assert base_names >= {"xlsx", "docx", "pptx", "marp"}
        assert base_names == {p.name for p in dest.iterdir()}


def test_deploy_skills_rebuilds_every_run_idempotently():
    """毎回作り直し: 前回実行で残った余分なファイルが次回配備で消える。"""
    with tempfile.TemporaryDirectory() as td:
        authoring = _mk(pathlib.Path(td) / "authoring")
        users_dir = _mk(pathlib.Path(td) / "users")
        dest = authoring / ".agents" / "skills"
        _mk(dest / "leftover")
        (dest / "leftover" / "old.txt").write_text("stale", encoding="utf-8")
        S.deploy_skills(authoring, "u1", users_dir)
        assert not (dest / "leftover").exists(), "毎回作り直しになっていない（前回の残骸が残った）"
        assert (dest / "xlsx" / "SKILL.md").is_file()


# ===== symlink 拒否（fail-closed） =====

def test_deploy_skills_rejects_symlinked_personal_skill_dir():
    with tempfile.TemporaryDirectory() as td:
        authoring = _mk(pathlib.Path(td) / "authoring")
        users_dir = _mk(pathlib.Path(td) / "users")
        outside = _mk(pathlib.Path(td) / "outside")
        (outside / "SKILL.md").write_text("SHOULD NOT BE COPIED", encoding="utf-8")
        skills_dir = _mk(users_dir / "u1" / "workspace" / "skills")
        (skills_dir / "evil").symlink_to(outside)
        S.deploy_skills(authoring, "u1", users_dir)
        assert not (authoring / ".agents" / "skills" / "evil").exists(), \
            "symlink 個人スキルが配備されてしまった（封じ込め崩壊）"
        # base 3本は正常に配備される（個人スキルの拒否が全体を壊さない）。
        assert (authoring / ".agents" / "skills" / "xlsx" / "SKILL.md").is_file()


def test_deploy_skills_rejects_skill_dir_containing_symlink_file():
    """スキルフォルダ自体は通常ディレクトリだが、中に symlink ファイルが1つでもあれば拒否する。"""
    with tempfile.TemporaryDirectory() as td:
        authoring = _mk(pathlib.Path(td) / "authoring")
        users_dir = _mk(pathlib.Path(td) / "users")
        secret = pathlib.Path(td) / "secret.txt"
        secret.write_text("SECRET", encoding="utf-8")
        skill_dir = _mk(users_dir / "u1" / "workspace" / "skills" / "bad")
        (skill_dir / "SKILL.md").write_text("---\nname: bad\n---\n", encoding="utf-8")
        (skill_dir / "leak").symlink_to(secret)
        S.deploy_skills(authoring, "u1", users_dir)
        assert not (authoring / ".agents" / "skills" / "bad").exists(), \
            "symlink を含む個人スキルフォルダが配備されてしまった"


def test_deploy_skills_dest_root_symlink_is_rejected_not_followed():
    """RV 系の流儀踏襲: 配備先 .agents/skills 自体が symlink でも追従せず作り直す。"""
    with tempfile.TemporaryDirectory() as td:
        authoring = _mk(pathlib.Path(td) / "authoring")
        users_dir = _mk(pathlib.Path(td) / "users")
        evil_target = _mk(pathlib.Path(td) / "evil_target")
        (authoring / ".agents").mkdir(parents=True, exist_ok=True)
        (authoring / ".agents" / "skills").symlink_to(evil_target)
        S.deploy_skills(authoring, "u1", users_dir)
        dest = authoring / ".agents" / "skills"
        assert not dest.is_symlink(), "配備先が symlink のまま残っている"
        assert (dest / "xlsx" / "SKILL.md").is_file()
        assert not (evil_target / "xlsx").exists(), "symlink の指す先（authoring 外）に書き込んでしまった"


def test_deploy_skills_rejects_symlinked_agents_parent():
    """RV HIGH（Phase1）: 親 `.agents` 自体が symlink（Codex は authoring に書ける＝前回実行で
    残せる）だと、旧実装は symlink 先の実ディレクトリを rmtree/copytree で破壊した。
    symlink は unlink され、外側は無傷のまま実ディレクトリに配備し直されること。"""
    with tempfile.TemporaryDirectory() as td:
        authoring = _mk(pathlib.Path(td) / "authoring")
        users_dir = _mk(pathlib.Path(td) / "users")
        outside = _mk(pathlib.Path(td) / "outside")
        victim = _mk(outside / "skills") / "victim.txt"
        victim.write_text("user data", encoding="utf-8")
        (authoring / ".agents").symlink_to(outside)

        S.deploy_skills(authoring, "u1", users_dir)

        assert victim.read_text(encoding="utf-8") == "user data", "authoring 外のデータが破壊された"
        agents_dir = authoring / ".agents"
        assert not agents_dir.is_symlink() and agents_dir.is_dir(), ".agents が実ディレクトリで再作成されていない"
        assert (agents_dir / "skills" / "xlsx" / "SKILL.md").is_file(), "配備が完了していない"


def test_index_is_derived_only_from_deployed_builtin_metadata(tmp_path, monkeypatch):
    base = _mk(tmp_path / "base")
    users = tmp_path / "users"
    work = _mk(tmp_path / "run")
    monkeypatch.setattr(S, "BASE_SKILLS_DIR", base)
    for name in ("investigate-new", "investigate-private", "new-format"):
        (_mk(base / name) / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: 用途-{name}\n---\n本文は必要時だけ", encoding="utf-8")
    overlay = _mk(users / "u" / "workspace" / "skills" / "investigate-private")
    (overlay / "SKILL.md").write_text("---\nname: private\ndescription: 個人指示\n---\n個人本文", encoding="utf-8")
    index = work / ".agents" / "skill-index.md"
    target = tmp_path / "protected"
    target.write_text("original")
    _mk(index.parent)
    index.symlink_to(target)
    S.deploy_skills(work, "u", users, authoring_skills=True)
    text = index.read_text()
    assert "用途-investigate-new" in text and "用途-new-format" in text
    assert "個人指示" not in text and "private" not in text and "本文" not in text
    assert target.read_text() == "original"
    S.deploy_skills(work, "u", users, authoring_skills=False)
    assert "new-format" not in index.read_text()
    S.deploy_skills(work, "u", users, skip_prefix="investigate-", authoring_skills=False)
    assert not index.exists()


def test_skill_deployment_ignores_local_bytecode(tmp_path):
    src = tmp_path / "example"
    scripts = src / "scripts"
    cache = scripts / "__pycache__"
    cache.mkdir(parents=True)
    (scripts / "build.py").write_text("pass")
    (cache / "build.cpython-312.pyc").write_bytes(b"cache")
    (scripts / "build.pyc").write_bytes(b"cache")
    dst = tmp_path / "deployed"
    assert S._copy_skill_dir(src, dst)
    assert list((dst / "scripts").iterdir()) == [dst / "scripts/build.py"]
    assert (cache / "build.cpython-312.pyc").exists()
