"""原本は常に現在の登録先を読む。検索用の派生物は原本の確認が取れたときだけ使う。"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from contextvars import ContextVar

from . import binding


_PENDING = object()


class _Check:
    def __init__(self, world, record):
        self.world = world
        self.record = record
        self.lock = threading.Lock()
        self.result = _PENDING

    def excluded(self):
        with self.lock:
            if self.result is _PENDING:
                self.result = _excluded(self.world, self.record)
            return self.result


_check: ContextVar[_Check | None] = ContextVar("publication_source_check", default=None)


@contextmanager
def checking(world):
    """同じ検索・回答で使う走査結果を、同じ公開先の読み取りに限って共有する。"""
    record = binding.current(world)
    previous = _check.get()
    if not record or (previous and previous.world == world and previous.record is record):
        yield
        return
    token = _check.set(_Check(world, record))
    try:
        yield
    finally:
        _check.reset(token)


def available(world: str) -> bool:
    """読み取り中は原本の一致を確認する。構築・更新中の派生物には適用しない。"""
    return excluded(world) == frozenset()


def excluded(world: str) -> frozenset[str] | None:
    """検索対象から外す旧原本の相対パス。None は照合不能で全件を使用しない。"""
    check = _check.get()
    if check is None:
        return frozenset()
    if check.world != world or binding.current(world) is not check.record:
        return None
    return check.excluded()


def _excluded(world, slot):
    from sherpa import path_rules, worlds
    from sherpa.ingest import resolve_settings, source_scan
    from . import state

    from .manifest import digest

    if slot.get("status") != "ready" or not slot.get("sig") or not slot.get("access"):
        return None
    try:
        root = worlds.world_dir(world)
        if not root:
            return None
        st = root.stat()
        access = digest([str(root.resolve()), st.st_dev, st.st_ino, path_rules.snapshot_env(world)])
        if access != slot["access"]:
            return None
        with worlds.pin_world_root(world, root):
            scan = source_scan._scan_walk(root)
            if not scan.walk.complete:
                return None
            resolve = resolve_settings.signature_of(world)
            if source_scan._sig(scan.parts, resolve) == slot["sig"]:
                return frozenset()
            previous = state.files(world, slot)
            if not previous:
                return None
            return _difference(previous, scan.parts, resolve, slot["sig"])
    except Exception:
        return None


def _difference(previous, parts, resolve, expected):
    from sherpa.ingest import source_scan

    # 同じ設定で公開時の署名が再現できる場合だけ、ファイルごとの除外を許す。
    old = sorted((name, *values[:3]) for name, values in previous.items())
    if any(None in item for item in old) or source_scan._sig(old, resolve) != expected:
        return None
    unchanged = {name for name, *stats in parts
                 if name in previous and previous[name][:3] == stats}
    if not unchanged:
        return None
    return frozenset(previous.keys() - unchanged)


def derived_roots(world: str):
    """Codex と grep に渡せる派生ルート（md、rag、展開先）。"""
    from sherpa import worlds

    if not available(world):
        return None
    return worlds.derived_md_dir(world), worlds.derived_rag_dir(world), worlds.archives_dir(world)
