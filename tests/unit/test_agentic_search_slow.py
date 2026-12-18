"""`test_agentic_search.py` のうち、1 秒以上かかるテスト。"""
from __future__ import annotations


import pytest

from sherpa import tool_dispatch as TD

from test_agentic_search import (  # noqa: F401
    _isolate_world_kb,
    _peak_bytes,
)
from sherpa import scope_sel

pytestmark = [pytest.mark.slow, pytest.mark.usefixtures('upstream_only_registry')]


def test_run_tool_read_doc_and_read_around_bounded_memory_for_large_file(monkeypatch, tmp_path):
    """20MB 超のファイルでも read_doc（総行数のカウントは要るが窓外の内容は保持しない）・read_around（目的の窓に
    達したら読み切らず打ち切る）のピーク割当はファイルサイズに比例しない。"""
    world = "read-bigfile-world"
    line = "x" * 200 + "\n"
    n = (20 * 1024 * 1024) // len(line) + 10
    content = line * n
    _isolate_world_kb(monkeypatch, tmp_path, world, {"big.md": content})
    assert len(content.encode("utf-8")) > 20 * 1024 * 1024
    res, peak = _peak_bytes(lambda: TD.run_tool("read_doc", {"doc_id": "big.md"}, world, scope_sel.ALL)[0])
    assert "error" not in res and res["total_lines"] == n and peak < 5 * 1024 * 1024
    res, peak = _peak_bytes(lambda: TD.run_tool("read_around", {"doc_id": "big.md", "line": 5, "window": 2}, world, scope_sel.ALL)[0])
    assert "error" not in res and res["text"].splitlines()[0] == f"3: {line.rstrip(chr(10))}"
    assert peak < 2 * 1024 * 1024
