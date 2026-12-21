"""評価に使う Codex ログを世代順に読み、判定には検索語・資料名を含めない。"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.reports.log_files import READ_ERRORS, list_generations, read_lines

_PRIVATE = re.compile(r" (?:query|range|doc|docs_omitted)=")
_END_RE = re.compile(r"sherpa\.codex: end conv=(\d+) .*?returncode=(-?\d+) .*?events=(\{[^}]*\})")


def log_head(line: str) -> str:
    return _PRIVATE.split(line, maxsplit=1)[0]


class CodexLog:
    """現行名の指定では過去世代も読み、明示された別名の記録はそのファイルだけを読む。"""

    def __init__(self, path: Path):
        self.paths = list_generations(path.parent, "codex", True) if path.name == "codex.log" else [path]
        self.missing = not self.paths

    def generation_lines(self, path: Path):
        try:
            yield from read_lines(path)
        except READ_ERRORS:
            self.missing = True

    def lines(self):
        for path in self.paths:
            yield from self.generation_lines(path)


def read_codex_log(path: Path | None, conversation_id) -> dict | None:
    """指定の会話の最後の CLI 終了行（終了コードとイベント件数）。無ければ None。"""
    if path is None or conversation_id is None:
        return None
    log = CodexLog(Path(path))
    for generation in reversed(log.paths):
        found = None
        for line in log.generation_lines(generation):
            if "sherpa.codex: end " not in line:
                continue
            match = _END_RE.search(log_head(line))
            if match and match.group(1) == str(conversation_id):
                found = match
        if found:
            try:
                events = ast.literal_eval(found.group(3))
            except (ValueError, SyntaxError):
                events = {}
            return {"returncode": int(found.group(2)), "events": events if isinstance(events, dict) else {}}
    return None


def check_tool_call(path: Path, conversation_id: int) -> bool:
    """Linux の動作確認で作った会話 1 件の終了と道具の成功を確認する。"""
    ended = called = False
    for line in CodexLog(path).lines():
        head = log_head(line)
        if f"sherpa.codex: end conv={conversation_id} " in head:
            ended = {"returncode=0", "mcp_calls=1"}.issubset(head.split())
        elif f"sherpa.codex: tool_call conv={conversation_id} " in head:
            called = "status=ok" in head.split()
    return ended and called


if __name__ == "__main__":
    sys.exit(0 if check_tool_call(Path(sys.argv[1]), int(sys.argv[2])) else 1)
