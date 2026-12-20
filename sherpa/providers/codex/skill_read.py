"""標準の手順だけを読むコマンドを資料調査から区別する。"""
from __future__ import annotations

import re
import shlex
from pathlib import Path

from ... import codex_skills

_INDEX = Path(".agents/skill-index.md")
_GUIDES = {Path(".agents/skills") / path.parent.name / "SKILL.md"
           for path in codex_skills.BASE_SKILLS_DIR.glob("*/SKILL.md")}


def _standard_path(st, path: Path) -> bool:
    if path.is_absolute():
        path = path.relative_to(st.run_dir)
    if path != _INDEX:
        if path not in _GUIDES:
            return False
        personal = st.users_dir / st.uid / "workspace" / "skills"
        if not personal.is_symlink() and (personal / path.parent.name).is_dir():
            return False
    target = st.run_dir
    for part in path.parts:
        target = target / part
        if target.is_symlink():
            return False
    return target.is_file()


def only_reads_skills(st, command: str) -> bool:
    """単純な cat の全引数が今回の標準索引・手順書と確かめられたときだけ真。"""
    if ".agents/" not in command or any(c in command for c in ";&|<>`$\r\n"):
        return False
    try:
        words = shlex.split(command)
        if (len(words) == 3 and words[1] in ("-c", "-lc")
                and re.fullmatch(r"(?:/(?:usr/)?bin/)?(?:ba|z)?sh", words[0])):
            words = shlex.split(words[2])
        if not words or words[0] not in ("cat", "/bin/cat", "/usr/bin/cat"):
            return False
        paths = words[2:] if words[1:2] == ["--"] else words[1:]
        return bool(paths) and all(_standard_path(st, Path(arg)) for arg in paths)
    except (OSError, ValueError):
        return False
