"""PostgreSQL の接続先とプール、個別接続の管理。"""
from __future__ import annotations

import atexit
import logging
import math
import os
import threading

import psycopg
from psycopg.rows import dict_row

# `routers/extras/base.py`/`ext/*.py` 等と共有するロガー。
_log = logging.getLogger("sherpa")


def _dsn() -> str:
    dsn = os.environ.get("SHERPA_PG_DSN")
    if dsn:
        return dsn
    database_url = os.environ.get("DATABASE_URL")
    if database_url:
        return database_url
    # フォールバックの password は PGPASSWORD ＞ POSTGRES_PASSWORD ＞ 既定（docker-compose.yml と同じ変数でそろえる）。
    return "host={h} port={p} dbname={d} user={u} password={pw}".format(
        h=os.environ.get("PGHOST", "localhost"), p=os.environ.get("PGPORT", "5432"),
        d=os.environ.get("PGDATABASE", "sherpa"), u=os.environ.get("PGUSER", "sherpa"),
        pw=os.environ.get("PGPASSWORD") or os.environ.get("POSTGRES_PASSWORD") or "sherpa_dev")


# PG コネクションプール。引数無しの `_connect()`（advisory/session-level lock を持たない通常の CRUD）だけをプールにする。
# `connect_timeout=`/`options=` 等の kwargs 付き呼び出し（`init_schema`/`_read_system_settings_fresh`/`worlds.py`/`ingest.py`/`usage_events.py`/`api_keys.py` の集計）は、接続ごとに値を変えられないため従来どおり ad-hoc な `psycopg.connect()` を使う。
# advisory lock を保持する `world_lock`/`world_lock_shared`/`world_registry_lock`/`workspace_file_lock` は `_connect()` を経由せず、専用の `psycopg.connect(..., autocommit=True)` を使う（session-level lock をプールの接続に残さない）。
_PG_POOL_LOCK = threading.Lock()
_PG_POOL = None  # 型: psycopg_pool.ConnectionPool（遅延 import・未生成時は None）。


def _make_pg_pool():
    from psycopg_pool import ConnectionPool

    min_size = max(0, int(os.environ.get("SHERPA_PG_POOL_MIN", "2")))
    max_size = max(min_size, int(os.environ.get("SHERPA_PG_POOL_MAX", "10")))
    # 取得タイムアウト（枯渇時は `psycopg_pool.PoolTimeout` を送出して打ち切る・env で調整可）。
    acquire_timeout = float(os.environ.get("SHERPA_PG_POOL_TIMEOUT", "10"))
    pool = ConnectionPool(
        _dsn(),
        min_size=min_size,
        max_size=max_size,
        open=True,
        timeout=acquire_timeout,
        kwargs={"row_factory": dict_row},  # 既存 `_connect()` と同じ row_factory。
        check=ConnectionPool.check_connection,  # 払い出す前に腐った接続を検知して作り直す。
    )
    atexit.register(_close_pg_pool_best_effort, pool)
    return pool


def _close_pg_pool_best_effort(pool) -> None:
    """プロセス終了時のクローズ（フォールバック）。lifespan（`sherpa.lifespan`）の shutdown が通常の終了を担い、lifespan を経由しない経路（テスト/CLI/OCR worker）のために `atexit` にも登録する（二重に呼ばれても `ConnectionPool.close()` は冪等）。"""
    try:
        pool.close(timeout=5.0)
    except Exception:
        pass


def _get_pg_pool():
    """プロセス内シングルトンの PG プール（遅延生成・スレッドセーフ）。
    `_dsn()` は生成時に一度だけ読む。プロセス起動後に `SHERPA_PG_DSN` を書き換えて接続先を切り替える経路は無く、足す場合は明示的なプール再生成が要る。
    """
    global _PG_POOL
    if _PG_POOL is not None:
        return _PG_POOL
    with _PG_POOL_LOCK:
        if _PG_POOL is None:
            _PG_POOL = _make_pg_pool()
    return _PG_POOL


def close_pg_pool(timeout: float = 5.0) -> None:
    """PG プールを閉じる（`sherpa.lifespan` の shutdown から呼ぶ）。未生成なら何もしない。多重呼び出し・`atexit` 経由の二重クローズは安全で、呼び出し後に `_connect()` が呼ばれれば新しいプールを遅延生成する。"""
    global _PG_POOL
    with _PG_POOL_LOCK:
        pool, _PG_POOL = _PG_POOL, None
    if pool is not None:
        try:
            pool.close(timeout=timeout)
        except Exception:
            _log.warning("PG プールのクローズに失敗しました（プロセス終了時のベストエフォート）", exc_info=True)


class PooledConnectionReleasedError(RuntimeError):
    """既にプールへ返却済みの `_PooledConnection` を使おうとした（呼び出し側のバグ）。返却後は物理接続への参照を切るため、属性アクセスは必ずこの例外になる（別リクエストへ貸し出された接続へ SQL を流さないため）。"""


class _PooledConnection:
    """`_connect()`（引数無し）の返り値ラッパー。
    `with _connect() as c:` は `c` を実接続（`psycopg.Connection`）に束縛し、commit/rollback は従来と同一で、ブロックを抜けるとソケットを閉じずプールへ返却する。
    `with` を使わず素の返り値へ `.execute()`/`.commit()`/`.close()` を呼ぶ使い方に備え、`__getattr__` で実接続へ委譲しつつ `.close()` だけプールへの返却に置き換える（素の `close()` はプール由来の接続を物理クローズして貸出中のまま失うため）。
    """

    __slots__ = ("_pool", "_conn", "_released")

    def __init__(self, pool, conn):
        self._pool = pool
        self._conn = conn
        self._released = False

    def __enter__(self):
        return self._conn.__enter__()

    def __exit__(self, exc_type, exc, tb):
        try:
            return self._conn.__exit__(exc_type, exc, tb)
        finally:
            self._release()

    def close(self) -> None:
        self._release()

    def _release(self) -> None:
        if self._released:
            return
        self._released = True
        conn, self._conn = self._conn, None  # 参照を切る（use-after-release を検出可能にする）。
        self._pool.putconn(conn)

    def __getattr__(self, name):
        if self._conn is None:
            # 返却済みの物理接続は別リクエストへ貸し出されている可能性があるため、属性アクセスを明示的に拒否する。
            raise PooledConnectionReleasedError(
                f"このプール接続は既に返却済みです（close()/with 終了後は再利用不可）: attribute={name!r}")
        return getattr(self._conn, name)


def _connect(**kw):
    from ..publication.binding import connection_options
    kw = connection_options(kw)
    if not kw:
        pool = _get_pg_pool()
        return _PooledConnection(pool, pool.getconn())
    return psycopg.connect(_dsn(), row_factory=dict_row, **kw)


def _connect_bounded(connect_timeout: float | None = None, statement_timeout_ms: int | None = None):
    """読み取り1回ごとに閉じる専用接続（プールを使わない）。
    どちらも None ならプールの `_connect()`。打ち切りはサーバー側の `statement_timeout` に任せ、クライアント側から例外を投げて接続を中断しない（中断した接続をプールへ戻すと次の問い合わせが壊れる）。
    """
    if connect_timeout is None and statement_timeout_ms is None:
        return _connect()
    kw: dict = {}
    if connect_timeout is not None:
        kw["connect_timeout"] = max(1, math.ceil(connect_timeout))
    if statement_timeout_ms is not None:
        kw["options"] = f"-c statement_timeout={int(statement_timeout_ms)}"
    from ..publication.binding import connection_options
    return psycopg.connect(_dsn(), row_factory=dict_row, **connection_options(kw))
