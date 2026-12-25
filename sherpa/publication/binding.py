"""一つの検索・回答・取り込みで使用する公開先と読取期間。"""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from contextvars import ContextVar


def __getattr__(name: str):
    if name == "PublicationBusy":
        from .errors import PublicationBusy
        return PublicationBusy
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _error(status, message):
    from fastapi import HTTPException
    return HTTPException(status, message)


_current = ContextVar("search_publication", default=None)
_held = ContextVar("publication_writers", default=frozenset())


def current(world=None):
    value = _current.get()
    if value and (world is None or value[0] == world):
        return value[1]
    return None


def secondary(world=None):
    return (current(world) or {}).get("slot") == "B"


def storage(world):
    return "publication:B:" + world if secondary(world) else world


def schema(world):
    return "search_b_" + hashlib.sha256(world.encode()).hexdigest()[:32]


def connection_options(kw):
    value = _current.get()
    if value and secondary():
        return {**kw, "options": (kw.get("options", os.getenv("PGOPTIONS", "")) + " -c search_path=" + schema(value[0]) + ",public").strip()}
    return kw


@contextmanager
def _lock(world, slot, *, write, wait_ms=0):
    from sherpa.store.db import _connect

    if (world, slot) in _held.get():
        yield
        return
    name = f"publication:{slot}:{world}"
    fn = "pg_try_advisory_xact_lock" if write else "pg_try_advisory_xact_lock_shared"
    with _connect(connect_timeout=5) as conn:
        if write and wait_ms:
            from psycopg.errors import LockNotAvailable
            from .errors import PublicationBusy

            # 待つのは削除開始前の取得だけ。取得後の処理は再実行しない。
            conn.execute(f"SET LOCAL lock_timeout = '{max(1, int(wait_ms))}ms'")
            try:
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (name,))
            except LockNotAvailable as exc:
                raise PublicationBusy(409, "検索データが使用中です。") from exc
        elif not conn.execute(f"SELECT {fn}(hashtextextended(%s, 0)) AS ok", (name,)).fetchone()["ok"]:
            from .errors import PublicationBusy
            raise PublicationBusy(409, "この検索データは使用中です。処理終了後に再度お試しください。")
        yield


@contextmanager
def exclusive(world, slot, *, wait_ms=0):
    with _lock(world, slot, write=True, wait_ms=wait_ms):
        token = _held.set(_held.get() | {(world, slot)})
        try:
            yield
        finally:
            _held.reset(token)


@contextmanager
def select(world, record):
    """物理データを選択。読取の排他は呼び出し元で保持する。"""
    token = _current.set((world, record))
    try:
        yield
    finally:
        _current.reset(token)


@contextmanager
def bind(world, record):
    from . import state
    from .storage import check_schema

    if current(world) == record:
        yield
        return
    with _lock(world, record["slot"], write=False):
        latest = state.read(world)
        selected = next((s for s in (latest["live"], latest.get("standby"))
                         if s and s["id"] == record["id"]), None) if latest else None
        if not selected or selected["status"] != "ready":
            raise _error(409, "検索データが変更されました。選び直してください。")
        if record["slot"] == "B":
            check_schema(world)
        from . import sources
        with select(world, selected), sources.checking(world):
            yield


def child_env():
    from . import sources
    if sources.in_direct_mode():
        return {"SHERPA_MCP_PUBLICATION": "originals-only"}
    record = current()
    return {"SHERPA_MCP_PUBLICATION": record["id"]} if record else {}


@contextmanager
def restore_env():
    from sherpa import mcp_context
    from . import state

    env = mcp_context.current()
    target = env.get("SHERPA_MCP_PUBLICATION")
    if not target:
        yield
        return
    world = env.get("SHERPA_MCP_WORLD")
    if target == "originals-only":
        from . import sources
        with sources.originals_only(world):
            yield
        return
    data = state.read(world) or {}
    selected = next((s for s in (data.get("live"), data.get("standby")) if s and s["id"] == target), None)
    if not selected:
        raise RuntimeError("検索データの指定が無効です")
    with bind(world, selected):
        yield


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()
