"""公開CIの通常試験と slow 試験をファイル単位で分配する。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

PARTS = 3
SLOW_PARTS = 2


def pytest_addoption(parser):
    choices = [str(i) for i in range(PARTS)] + [f"slow-{i}" for i in range(SLOW_PARTS)]
    parser.addoption("--ci-manifest", type=Path)
    parser.addoption("--ci-part", choices=choices, required=True)


def part(path: str) -> int:
    # 所要時間の長い MCP・メモリ・関数の試験を別の組に振り分ける。
    return hashlib.sha256(path.encode()).digest()[-2] % PARTS


def slow_part(path: str) -> int:
    # 時間の長い検索範囲の試験と停止処理の試験を別の組に分ける。
    return hashlib.sha256(path.encode()).digest()[17] % SLOW_PARTS


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    label = str(config.getoption("--ci-part"))
    assign = slow_part if label.startswith("slow-") else part
    target = int(label.removeprefix("slow-"))
    keep, other = [], []
    for item in items:
        rel = item.path.relative_to(config.rootpath).as_posix()
        (keep if assign(rel) == target else other).append(item)
    manifest = config.getoption("--ci-manifest")
    if manifest:
        data = {"all": [i.nodeid for i in items], "selected": [i.nodeid for i in keep]}
        manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    items[:] = keep
    config.hook.pytest_deselected(items=other)
