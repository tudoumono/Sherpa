"""同じ埋め込み設定の検索データ間で、必要なベクトルだけを複製する。"""
from __future__ import annotations

import sqlite3
from contextlib import closing

from . import binding


def prefix(record):
    """移行元のキャッシュは従来のキーを使う。新規構築では宛先の違いも区別する。"""
    if not record or record.get("legacy_cache"):
        return ""
    settings = record["settings"]
    target = settings.get("target")
    return (str(target) if target else record["id"]) + ":"


def _same_model(a, b):
    if not a or not b or a["slot"] == b["slot"]:
        return False
    sa, sb = a["settings"], b["settings"]
    return all(sa.get(k) and sa[k] == sb.get(k) for k in ("provider", "model", "dimensions", "target"))


def _proven(world, record, conn):
    """`conn`（もう一方の側）のベクトルを `record` の側で使ってよいか。Infinity は同じ名前のまま中身が替わりうるので、両側の控えで確かめる。"""
    from ..es import embed_keep

    settings = record["settings"]
    if settings["provider"] != "infinity":
        return True
    ec = {"provider": settings["provider"], "model": settings["model"], "dim": settings["dimensions"], "url": settings.get("url")}
    with binding.select(world, record):
        return embed_keep.same_target(world, ec, conn)


def _source(world, record):
    from . import state

    data = state.read(world)
    if not data:
        return None
    for other in (data["live"], data.get("standby")):
        if _same_model(record, other) and other["status"] == "ready":
            return other
    return None


def _location(world, record):
    from ..es import embed_cache

    with binding.select(world, record):
        path = embed_cache._embed_cache_db_path(world)
    if not path.is_file() or path.is_symlink():
        return None
    kind = embed_cache._embed_cache_kind(path)
    return path.resolve().as_uri() + "?mode=ro", kind, embed_cache._EMBED_CACHE_TABLES[kind]


def copy_missing(world, keys, dim):
    """別の SQLite に書かず、参照元がなくなった後でも使えるよう自分の側に保存する。"""
    from ..es import embed_cache

    record = binding.current(world)
    if not keys or not record or record["settings"].get("dimensions") != dim:
        return {}
    other = _source(world, record)
    if not other:
        return {}
    local, remote = prefix(record), prefix(other)
    names = {remote + key[len(local):]: key for key in keys if key.startswith(local)}
    vectors = {}
    try:
        location = _location(world, other)
        if not location:
            return {}
        uri, kind, table = location
        with closing(sqlite3.connect(uri, uri=True, timeout=1, factory=embed_cache._EmbedConn)) as conn:
            conn.kind, conn.table = kind, table
            if not _proven(world, record, conn):
                return {}
            embed_cache._read_vectors(conn, list(names), dim, vectors)
    except (sqlite3.Error, OSError, ValueError):
        return {}
    hits = {names[k]: v for k, v in vectors.items()}
    if hits:
        embed_cache._embed_cache_write_batch(world, hits, hits)
    return hits


def shared_bytes(world, data):
    """両方のキーに対応する、待機側のベクトルの大きさ。読み取れなければ共有分を断定しない。"""
    current, other = data["live"], data.get("standby")
    if not _same_model(current, other):
        return 0
    try:
        left, right = _location(world, current), _location(world, other)
        if not left or not right:
            return 0
        with closing(sqlite3.connect(right[0], uri=True, timeout=1)) as conn:
            if not _proven(world, current, conn):
                return 0
            conn.execute("ATTACH DATABASE ? AS published", (left[0],))
            src, dst = prefix(current), prefix(other)
            row = conn.execute(
                f"SELECT sum(length(b.vec)) FROM main.{right[2]} b "
                f"WHERE substr(b.key,1,?)=? AND EXISTS (SELECT 1 FROM published.{left[2]} a "
                "WHERE a.key=? || substr(b.key,?))",
                (len(dst), dst, src, len(dst) + 1)).fetchone()
            return row[0] or 0
    except (sqlite3.Error, OSError):
        return 0
