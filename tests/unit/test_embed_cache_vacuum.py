"""埋め込みキャッシュ（SQLite）の剪定の後の圧縮（VACUUM）。

要らない行の削除は続け、圧縮は取り戻せる量が十分で、作業用の空きが足りるときだけにする。
外部境界は SQLite（送った SQL を記録するだけ）と空きの照会（`shutil.disk_usage`）。
"""
from __future__ import annotations

import logging
import shutil
import sqlite3
from array import array

import pytest

from sherpa import worlds
from sherpa.es import embed_cache


@pytest.fixture
def vacuums(monkeypatch, tmp_path) -> list:
    """剪定が SQLite へ送った VACUUM の記録。"""
    monkeypatch.setattr(worlds, "semantic_dir", lambda w: tmp_path / w / "semantic")
    seen: list = []
    real = sqlite3.connect

    def connect(*a, **k):
        conn = real(*a, **k)
        conn.set_trace_callback(lambda sql: seen.append(sql) if sql.strip().upper() == "VACUUM" else None)
        return conn
    monkeypatch.setattr(sqlite3, "connect", connect)
    return seen


def _seed(world: str, n: int, dim: int) -> list:
    keys = [f"k{i:05d}" for i in range(n)]
    vec = array("b", [64] * dim)
    embed_cache._embed_cache_write_batch(world, dict.fromkeys(keys), quantized=dict.fromkeys(keys, vec))
    return keys


def test_keeping_every_row_twice_never_vacuums(vacuums):
    """1 万件を全部残す剪定を 2 回流しても、圧縮しない（落とした生存キーの表の空きページだけでは取り戻す量が小さい）。"""
    keys = _seed("keep-all", 10_000, 1024)
    embed_cache._prune_embed_cache("keep-all", keys)
    embed_cache._prune_embed_cache("keep-all", keys)
    assert vacuums == []
    assert len(embed_cache._embed_cache_lookup_batch("keep-all", keys, 1024)) == 10_000


def test_vacuum_is_skipped_and_logged_when_working_space_is_short(vacuums, monkeypatch, caplog):
    """多くの行を消しても、置き場の空きが圧縮の作業に足りなければ圧縮を見送って記録を残す。行の削除はする。空きが戻れば圧縮する。"""
    keys = _seed("short-space", 1000, 1536)
    free = {"n": 1024 ** 2}
    real_usage = shutil.disk_usage
    monkeypatch.setattr(shutil, "disk_usage", lambda p: real_usage(p)._replace(free=free["n"]))
    with caplog.at_level(logging.WARNING):
        embed_cache._prune_embed_cache("short-space", keys[:1])
    assert vacuums == []
    assert any("圧縮を見送りました" in r.getMessage() for r in caplog.records)
    assert embed_cache._embed_cache_lookup_batch("short-space", keys[:2], 1536).keys() == {keys[0]}
    free["n"] = 1024 ** 4
    embed_cache._prune_embed_cache("short-space", keys[:1])
    assert len(vacuums) == 1
