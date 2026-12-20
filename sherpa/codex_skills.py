"""Codex 実行前に authoring/.agents/skills へスキルを配備する。

ベーススキル（`sherpa/skills_base/{xlsx,docx,pptx}/`）＋個人スキル（`users/{uid}/workspace/skills/<name>/`）を、
実行の直前に毎回作り直しでコピーする（同名は個人が置換）。symlink は一切追従しない。
呼び出し側で try/except すること（配備に失敗しても Codex 実行は継続してよい）。
設計: docs/design/codex.md「実行の構成」
"""
from __future__ import annotations

import logging
import os
import re
import shutil
from pathlib import Path

from . import tool_names

_log = logging.getLogger("sherpa")

# ベーススキル原本（リポジトリ管理・READ-ONLY）
BASE_SKILLS_DIR = Path(__file__).resolve().parent / "skills_base"
# 調べる手順のスキルの名前の頭（それ以外のベーススキルは資料作成用）。
INVESTIGATE_PREFIX = "investigate-"
INDEX_HEADER = "# 今回使える標準手順（.agents/skills/<名前>/SKILL.md）"


def _has_symlink_inside(root: Path) -> bool:
    """root 配下（root 自身は含まない）に symlink が1つでもあれば True。"""
    try:
        return any(p.is_symlink() for p in root.rglob("*"))
    except OSError:
        return True


def _copy_skill_dir(src: Path, dst: Path, ollama: bool = False) -> bool:
    """1スキル分を src → dst へコピー。src 自身または配下に symlink があれば拒否（fail-closed）。"""
    if src.is_symlink() or not src.is_dir():
        _log.warning("codex_skills: skip non-dir/symlink skill source: %s", src)
        return False
    if _has_symlink_inside(src):
        _log.warning("codex_skills: symlink inside skill source rejected: %s", src)
        return False
    try:
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
        if ollama:
            for md in dst.rglob("*.md"):
                md.write_text(tool_names.qualify_tool_names(md.read_text(encoding="utf-8"), True), encoding="utf-8")
        return True
    except Exception as e:
        _log.warning("codex_skills: copy failed for %s -> %s: %s", src, dst, e)
        return False


def skill_index_entry(skill: Path) -> str | None:
    """同梱した入口の先頭から一行の用途だけを取る。"""
    path = skill / "SKILL.md"
    if not re.fullmatch(r"[a-z0-9-]+", skill.name) or path.is_symlink():
        return None
    try:
        with path.open(encoding="utf-8") as f:
            start, header, _ = f.read(2048).split("---\n", 2)
    except (OSError, ValueError):
        return None
    if start:
        return None
    desc = next((line.partition(":")[2].strip() for line in header.splitlines()
                 if line.startswith("description: ")), "")
    return f"- {skill.name} — {desc[:160]}" if desc else None


def _write_index(agents_dir: Path, entries: tuple[str, ...]) -> None:
    """個人の説明や、同名で置き換わった手順を標準の一覧に載せない。"""
    target = agents_dir / "skill-index.md"
    if target.exists() or target.is_symlink():
        target.unlink()
    if entries:
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(INDEX_HEADER + "\n")
            out.write("\n".join(entries) + "\n")


def deploy_skills(authoring: Path, uid: str, users_dir: Path, *, skip_prefix: str | None = None,
                  ollama: bool = False, authoring_skills: bool = True) -> tuple[str, ...]:
    """authoring/.agents/skills を毎回作り直し、個人オーバーレイ後の標準手順の要約を返す。

    `skip_prefix` を指定すると、その名前で始まるスキル（base・個人とも）を配備しない。`ollama` が真なら、ベーススキルの md の道具の名前を `mcp__sherpa.` つきで書く。
    `authoring_skills` が偽なら、ベースの資料作成用スキル（`investigate-` で始まらないもの）を配備しない。
    """
    # 親 `.agents` 自体の symlink も拒否する（authoring 外の削除・書込を防ぐ）。symlink なら unlink して作り直す
    agents_dir = authoring / ".agents"
    if agents_dir.is_symlink():
        agents_dir.unlink()
    dest_root = agents_dir / "skills"
    if dest_root.is_symlink():
        dest_root.unlink()
    elif dest_root.exists():
        shutil.rmtree(dest_root, ignore_errors=True)
    dest_root.mkdir(parents=True, exist_ok=True)

    def _skip(name: str) -> bool:
        return skip_prefix is not None and name.startswith(skip_prefix)

    entries = {}
    # ベースを先に配備
    if BASE_SKILLS_DIR.is_dir():
        for base_skill in sorted(p for p in BASE_SKILLS_DIR.iterdir() if p.is_dir()):
            if _skip(base_skill.name) or not (authoring_skills or base_skill.name.startswith(INVESTIGATE_PREFIX)):
                continue
            if _copy_skill_dir(base_skill, dest_root / base_skill.name, ollama):
                summary = skill_index_entry(base_skill)
                if summary:
                    entries[base_skill.name] = summary

    # 個人オーバーレイ（同名は個人が置換。無くても正常）
    personal_root = users_dir / uid / "workspace" / "skills"
    if not personal_root.is_symlink() and personal_root.is_dir():
        for personal_skill in sorted(p for p in personal_root.iterdir() if p.is_dir()):
            if _skip(personal_skill.name):
                continue
            entries.pop(personal_skill.name, None)
            dst = dest_root / personal_skill.name
            if dst.exists() or dst.is_symlink():
                shutil.rmtree(dst, ignore_errors=True) if not dst.is_symlink() else dst.unlink()
            _copy_skill_dir(personal_skill, dst)
    skill_index = tuple(entries.values())
    _write_index(agents_dir, skill_index)
    return skill_index
