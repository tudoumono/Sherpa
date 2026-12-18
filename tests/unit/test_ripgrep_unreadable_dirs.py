"""`ripgrep_search` は読めずに飛ばしたフォルダの数を `unreadable_dirs` に載せる。"""
from __future__ import annotations

import os

from sherpa import tool_dispatch as TD
from test_agentic_search import _isolate_world_kb
from sherpa import scope_sel


def test_ripgrep_reports_unreadable_dirs(monkeypatch, tmp_path):
    world = "rg-unreadable-dirs"
    _isolate_world_kb(monkeypatch, tmp_path, world, {"ok.md": "other\n", "locked/in.md": "NEEDLE\n"})
    locked = tmp_path / "kb" / world / "locked"
    locked.chmod(0)
    try:
        res, *_ = TD.run_tool("ripgrep_search", {"query": "NEEDLE"}, world, scope_sel.ALL)
    finally:
        locked.chmod(0o755)
    if os.geteuid() != 0:  # root は権限 0 のフォルダも開けてしまう
        assert res["unreadable_dirs"] == 1
