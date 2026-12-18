"""道具の結果の期待値（小さい予算のケースを含む全部）に、途中で切れた資料の識別子（パス）が無いことを機械的に確かめる。

ある期待値のファイルの中で、パスの欄の値 A が別の値 B の真の先頭部分で、B の続きの文字が区切り（`/`・`.`）でなく、
A がフォルダ（フォルダの一覧の要素・配下のパスがある）でなければ、A は B を途中で切ったものとみなす（例: `sysA/docs/manual` と `sysA/docs/manual_00.md`）。
"""
from __future__ import annotations

import bisect
import json
from pathlib import Path

_GOLDENS = Path(__file__).resolve().parent / "goldens"
_KEYS = frozenset({"path", "doc_id", "rel_path", "file", "doc", "source_path", "origin_doc"})
_LIST_KEYS = frozenset({"paths", "docs", "folders", "files", "doc_ids"})


def _paths(node, out: set, folders: set) -> None:
    if isinstance(node, dict):
        is_folder = "total_files" in node or "subfolders" in node   # folder_tree の要素
        for k, v in node.items():
            if k in _KEYS and isinstance(v, str):
                (folders if is_folder else out).add(v)
            elif k in ("folder", "path_prefix") and isinstance(v, str):
                folders.add(v)
            elif k in _LIST_KEYS and isinstance(v, list):
                (folders if k == "folders" else out).update(x for x in v if isinstance(x, str))
            _paths(v, out, folders)
    elif isinstance(node, list):
        for v in node:
            _paths(v, out, folders)


def clipped_paths(golden) -> list[tuple[str, str]]:
    """期待値 1 つの中の、途中で切れたとみなすパスと、その元のパスの組。"""
    found: set = set()
    folders: set = set()
    _paths(golden, found, folders)
    ordered = sorted(p for p in found | folders if "/" in p and not p.startswith("/"))
    out = []
    for a in ordered:
        if a in folders or any(p.startswith(a + "/") for p in ordered):
            continue   # フォルダ
        i = bisect.bisect_right(ordered, a)
        while i < len(ordered) and ordered[i].startswith(a):
            if ordered[i][len(a)] not in "/.":
                out.append((a, ordered[i]))
                break
            i += 1
    return out


def test_the_check_finds_a_clipped_path():
    assert clipped_paths({"impact": [{"path": "sysA/docs/manual"}, {"path": "sysA/docs/manual_00.md"}]}) == [
        ("sysA/docs/manual", "sysA/docs/manual_00.md")]
    assert clipped_paths({"docs": ["a/b.md", "a/b.md.rag.md"], "folders": ["a/b", "a/b/c"]}) == []


def test_no_golden_has_a_clipped_path():
    bad = []
    for f in sorted(_GOLDENS.rglob("*.json")):
        try:
            golden = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            continue
        bad += [(f.relative_to(_GOLDENS).as_posix(), a, b) for a, b in clipped_paths(golden)]
    assert bad == []
