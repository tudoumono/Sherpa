"""公開CIの通常試験をファイル単位で分配する。"""
from __future__ import annotations

import hashlib

import pytest


PARTS = 3


def pytest_addoption(parser):
    parser.addoption("--ci-part", type=int, choices=range(PARTS), required=True)


def part(path: str) -> int:
    # 所要時間の長い MCP・メモリ・関数の試験を別の組に振り分ける。
    return hashlib.sha256(path.encode()).digest()[-2] % PARTS


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    target = config.getoption("--ci-part")
    keep, other = [], []
    for item in items:
        rel = item.path.relative_to(config.rootpath).as_posix()
        (keep if part(rel) == target else other).append(item)
    items[:] = keep
    config.hook.pytest_deselected(items=other)
