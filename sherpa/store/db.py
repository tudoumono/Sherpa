"""store の基盤: DSN・接続・advisory lock・スキーマ初期化。
`_KB_ID`・`_SCHEMA`（DDL の並び。本文は `schema_*.py`）・`_inited`・`_dsn`・`_connect`・`init_schema`・`_ensure`・`world_lock`・`workspace_file_lock` を持つ。`_SCHEMA` の内容は `tests/unit/test_store_surface.py` の golden ハッシュで固定されている。
`init_schema` は `pg_advisory_lock` で直列化され、記録専用の `schema_version` 表と readiness 判定用の `schema_ready()` を持つ。
設計: docs/design/data.md「PostgreSQL（主な表と役割）」
"""
from __future__ import annotations

import atexit
import contextlib
import hashlib
import logging
import math
import os
import threading
import time

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Json

from . import external_send
from .schema_accounts import AUTH_SCHEMA, USER_SETTINGS_SCHEMA
from .schema_base import BASE_SCHEMA
from .schema_ingest import INGEST_SCHEMA, MCP_SCHEMA
from .schema_jobs import JOBS_SCHEMA
from .schema_metrics import METRICS_SCHEMA
from .schema_ocr import OCR_SCHEMA
from .schema_site import SITE_SCHEMA

# `routers/extras/base.py`/`ext/*.py` 等と共有するロガー。
_log = logging.getLogger("sherpa")

# 単一 KB 前提。SQL バインドはこの定数に固定する。DB カラム `kb_id`（DEFAULT 'global'）は既存データのため残す。
_KB_ID = "global"

_SCHEMA = [
    *BASE_SCHEMA, *INGEST_SCHEMA, *MCP_SCHEMA, *USER_SETTINGS_SCHEMA, *OCR_SCHEMA, *AUTH_SCHEMA,
    *SITE_SCHEMA, *METRICS_SCHEMA, *JOBS_SCHEMA,
]
# usage_stats の期間絞り（`_usage_period_bounds`）が messages.created_at の索引を使えるようにする索引。`_USAGE_TURN_CTE` の `touched`（期間の候補メッセージを絞るサブクエリ）が使う。
# `_SCHEMA` には含めない（既存の大規模 messages では素の CREATE INDEX が起動の単一トランザクション内で長時間かかり、readiness 未達のまま強制終了→再起動を繰り返しうるため）。`ensure_messages_created_at_index()` が別 autocommit 接続で `CREATE INDEX CONCURRENTLY` を実行し、`init_schema()` はその完了を待たない（background daemon thread）。
_MESSAGES_CREATED_AT_INDEX = "idx_messages_created_at"
# pg_get_indexdef() の出力に含まれるはずの断片で、想定通りの単純索引（複合索引や別列の索引ではない）かを判定する簡易マーカー。
_MESSAGES_CREATED_AT_INDEXDEF_FRAGMENT = "(created_at)"

# 索引構築の直列化用鍵。まず schema 初期化（init_schema の advisory lock）と同じ鍵を取得→即解放して「他プロセスの schema DDL 実行中は索引構築を始めない」バリアにし、続けて索引構築専用の鍵で `pg_try_advisory_lock` する（取れなければ何もせず return）。
_SCHEMA_LOCK_KEY = int.from_bytes(hashlib.sha1(f"schema:{_KB_ID}".encode("utf-8")).digest()[:8],
                                  "big", signed=True)
# 索引構築専用の鍵は pg_advisory_lock の 2 引数形（class_id, key）を使う。1 引数形は world_lock 等の `sha1` 由来の鍵と同じ 64bit 空間を共有して衝突しうるため、別名前空間の固定の整数ペアにする（`tests/integration/test_schema_init_r5.py` の衝突なしテストで固定）。
_CREATED_AT_INDEX_LOCK_CLASSID = 0x50455246  # "PERF" の ASCII 値由来の固定クラス ID。
_CREATED_AT_INDEX_LOCK_KEY = 1
_AUDIT_ASSISTANT_MSG_INDEX_LOCK_KEY = 2

# 評価・改善ログが `chat.turn` 監査の `message_id_assistant` で回答の質問側を引く（`list_feedback_turns`/`list_export_messages` の LATERAL）ための部分の式索引。`_SCHEMA` に含めない理由は上と同じ。
_AUDIT_ASSISTANT_MSG_INDEX = "idx_audit_chat_turn_assistant_msg"
_AUDIT_ASSISTANT_MSG_INDEXDEF_FRAGMENT = "message_id_assistant"


def _ensure_concurrent_index(name: str, create_sql: str, indexdef_fragment: str, lock_key: int,
                             purpose: str) -> None:
    """大きな既存表の索引 `name` を CONCURRENTLY で作成する（別 autocommit 接続・非ブロッキング）。単一 worker 前提。
    次の 2 段の advisory lock を掛ける:
    ① `_SCHEMA_LOCK_KEY`（schema 初期化と同じ鍵）を取得→即解放して、他プロセスの `init_schema()` の DDL 完了まで待つ。
    ② `_CREATED_AT_INDEX_LOCK_CLASSID`/`lock_key`（2 引数形）を `pg_try_advisory_lock` で取得できたときだけ検査・修復・作成を行う。取れなければ他プロセスが処理中とみなして警告ログを残して return する（`indisvalid=false` は構築中の正常な中間状態でもあり、ロック無しで DROP すると構築中の索引を壊しうる）。
    CONCURRENTLY は構築失敗時に INVALID な索引が残りうるため、ロック保持下で `pg_index.indisvalid` を確認し、INVALID なら `DROP INDEX CONCURRENTLY` してから作り直す（冪等）。同名で定義が `indexdef_fragment` を含まない有効な索引は壊さず警告のみ。DB 不達等の例外はログのみで握る（索引が無くても結果は変わらず `purpose` の性能にだけ影響する）。
    """
    conn = None
    try:
        conn = psycopg.connect(_dsn(), autocommit=True, row_factory=dict_row,
                               connect_timeout=_INIT_CONNECT_TIMEOUT)
        conn.execute("SELECT pg_advisory_lock(%s)", (_SCHEMA_LOCK_KEY,))
        try:
            pass  # バリアのみ: 他プロセスの schema DDL 完了を待つ（本体はロック解放後）。
        finally:
            try:
                conn.execute("SELECT pg_advisory_unlock(%s)", (_SCHEMA_LOCK_KEY,))
            except Exception:
                pass

        got_lock = conn.execute(
            "SELECT pg_try_advisory_lock(%s, %s) AS got",
            (_CREATED_AT_INDEX_LOCK_CLASSID, lock_key),
        ).fetchone()["got"]
        if not got_lock:
            # 他プロセスが処理中（正常な CONCURRENTLY 構築中を含む）。何もせず次回の init_schema() での再試行に委ねる。
            _log.warning("%s の作成をスキップしました（他プロセスが処理中のため advisory lock を"
                        "取得できず）。次回起動時に再試行します。", name)
            return
        try:
            row = conn.execute(
                "SELECT i.indisvalid, pg_get_indexdef(c.oid) AS indexdef "
                "FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE c.relname = %s",
                (name,),
            ).fetchone()
            if row is not None and not row["indisvalid"]:
                conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
                row = None
            if row is not None:
                # 有効な同名索引が既にある。定義が想定と異なる場合は、別索引を壊さないよう DROP/CREATE せず警告ログのみ残す。
                if indexdef_fragment not in (row["indexdef"] or ""):
                    _log.warning(
                        "%s という名前の索引が既に存在しますが、想定の定義（%s を含む）と"
                        "異なります（現在の定義: %s）。誤って別目的の索引を壊さないよう "
                        "DROP/CREATE をスキップしました。運用者による確認が必要です。",
                        name, indexdef_fragment, row["indexdef"],
                    )
                return
            conn.execute(create_sql)
        finally:
            try:
                conn.execute("SELECT pg_advisory_unlock(%s, %s)",
                            (_CREATED_AT_INDEX_LOCK_CLASSID, lock_key))
            except Exception:
                pass
    except Exception as e:
        _log.warning("%s の作成に失敗しました（%s の性能にのみ影響・次回起動時に"
                    "再試行します）: %s", name, purpose, e)
    finally:
        if conn is not None:
            conn.close()


def ensure_messages_created_at_index() -> None:
    """`idx_messages_created_at` を作成する（手順は `_ensure_concurrent_index`）。"""
    _ensure_concurrent_index(
        _MESSAGES_CREATED_AT_INDEX,
        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_MESSAGES_CREATED_AT_INDEX} ON messages (created_at)",
        _MESSAGES_CREATED_AT_INDEXDEF_FRAGMENT, _CREATED_AT_INDEX_LOCK_KEY, "usage_stats")


def ensure_audit_assistant_message_index() -> None:
    """`idx_audit_chat_turn_assistant_msg` を作成する（手順は `_ensure_concurrent_index`）。"""
    _ensure_concurrent_index(
        _AUDIT_ASSISTANT_MSG_INDEX,
        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_AUDIT_ASSISTANT_MSG_INDEX} "
        "ON audit_log (((detail->>'message_id_assistant')::integer), id) WHERE action = 'chat.turn'",
        _AUDIT_ASSISTANT_MSG_INDEXDEF_FRAGMENT, _AUDIT_ASSISTANT_MSG_INDEX_LOCK_KEY,
        "評価・改善ログの質問との対応付け")


_created_at_index_thread_started = False
_audit_index_thread_started = False


def _ensure_messages_created_at_index_background() -> None:
    """大きな既存表の索引（`ensure_messages_created_at_index()`・`ensure_audit_assistant_message_index()`）を、それぞれ daemon スレッドで一度だけ起動する（プロセス生存期間で 1 回）。"""
    global _created_at_index_thread_started, _audit_index_thread_started
    if not _created_at_index_thread_started:
        _created_at_index_thread_started = True
        threading.Thread(target=ensure_messages_created_at_index, daemon=True,
                         name="sherpa-idx-messages-created-at").start()
    if not _audit_index_thread_started:
        _audit_index_thread_started = True
        threading.Thread(target=ensure_audit_assistant_message_index, daemon=True,
                         name="sherpa-idx-audit-assistant-msg").start()


# コード側スキーマの内容ハッシュ（`schema_version` スタンプ用・記録専用）。`tests/unit/test_store_surface.py` の golden 算出式（sha256("\n".join(_SCHEMA))）と同一。
_SCHEMA_HASH = hashlib.sha256("\n".join(_SCHEMA).encode("utf-8")).hexdigest()


_inited = False

# init_schema の接続確立タイムアウト（秒）。lifespan 起動時と /healthz の readiness リトライの両方から呼ばれるため、PG 不達で無期限にブロックしない上限を置く。
_INIT_CONNECT_TIMEOUT = 5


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
    if not kw:
        pool = _get_pg_pool()
        return _PooledConnection(pool, pool.getconn())
    # kwargs 付き（`connect_timeout=`/`options=`）はプール非対応。従来どおり ad-hoc 接続。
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
    return psycopg.connect(_dsn(), row_factory=dict_row, **kw)


def _ensure_unless_bounded(connect_timeout: float | None, statement_timeout_ms: int | None) -> None:
    """上限付きの読み取り（状態コマンド）はスキーマ初期化を走らせない（schema の lock と DDL は上限の外で待つため）。引数なしの従来の呼び出しは `_ensure()`。"""
    if connect_timeout is None and statement_timeout_ms is None:
        _ensure()


def _world_lock_key(world_id) -> int:
    """`world_lock`/`world_lock_shared` 共通のキー導出（同じ world_id は同じ鍵になる）。"""
    return int.from_bytes(hashlib.sha1(f"{_KB_ID}:{world_id}".encode("utf-8")).digest()[:8],
                          "big", signed=True)


@contextlib.contextmanager
def world_lock(world_id, *, timeout_ms: int | None = None):
    """world 単位の Postgres advisory lock（排他・取り込み/削除/rebind を直列化）。複数 worker/プロセスでも有効。
    `world_lock_shared`（共有）と同じ鍵を使うため、共有ロックの全保持者が解放されるまで待ち、保持中は共有ロックも待たされる。
    `timeout_ms`（省略可）: 取得できないまま指定ミリ秒を超えたら `psycopg.errors.LockNotAvailable` を送出する。省略時は無制限に待つ。対話的な HTTP 操作（手動 `/extract` 等）が 409/503 を即座に返すために使う。
    """
    _ensure()
    key = _world_lock_key(world_id)
    conn = psycopg.connect(_dsn(), autocommit=True)  # session-level lock（tx に縛らない）。
    try:
        if timeout_ms is not None:
            conn.execute(f"SET lock_timeout = '{max(1, int(timeout_ms))}ms'")
        conn.execute("SELECT pg_advisory_lock(%s)", (key,))
        yield
    finally:
        # unlock は best-effort。session-level advisory lock は接続 close で必ず解放されるため、unlock の失敗で `with` 本体の元例外を隠さない。
        try:
            conn.execute("SELECT pg_advisory_unlock(%s)", (key,))
        except Exception:
            pass
        finally:
            conn.close()


@contextlib.contextmanager
def world_lock_shared(world_id, *, timeout_ms: int | None = None, connect_timeout: float | None = None):
    """world 単位の Postgres advisory lock（共有・読み取り専用処理向け）。
    `world_lock`（排他）と同じ鍵（`_world_lock_key`）を `pg_advisory_lock_shared` で取得する。共有ロックの保持者同士は待たず、`world_lock`（rebind/削除/取り込み）とは相互排他になる（読み取り中の rebind による原本 root と派生物/索引の世代の食い違いを防ぐ）。
    `timeout_ms`（省略可）: 取得できないまま指定ミリ秒を超えたら `psycopg.errors.LockNotAvailable` を送出する。省略時は無制限に待つ。接続確立に要した時間を差し引いた残りだけを、接続確立後の `SET lock_timeout` に渡す（残りが 1ms 未満でも 0 にはせず最小 1ms へクランプ＝0 は無制限待ちになるため）。
    `connect_timeout`（省略可・秒）: `psycopg.connect(connect_timeout=...)` へ渡す。整数秒へ切り上げ・最小 1 秒でクランプする（psycopg 3.3.4 は整数秒しか扱わず、1 秒未満は 0＝無制限に丸まるため）。
    """
    _ensure()
    key = _world_lock_key(world_id)
    connect_kwargs = {"autocommit": True}
    if connect_timeout is not None:
        connect_kwargs["connect_timeout"] = max(1, math.ceil(connect_timeout))
    connect_started = time.monotonic()
    conn = psycopg.connect(_dsn(), **connect_kwargs)
    try:
        if timeout_ms is not None:
            elapsed_ms = (time.monotonic() - connect_started) * 1000
            remaining_ms = max(1, int(timeout_ms - elapsed_ms))
            # SET はバインドパラメータを受け付けないため、内部計算済みの int を直接埋め込む。
            conn.execute(f"SET lock_timeout = '{remaining_ms}ms'")
        conn.execute("SELECT pg_advisory_lock_shared(%s)", (key,))
        yield
    finally:
        try:
            conn.execute("SELECT pg_advisory_unlock_shared(%s)", (key,))
        except Exception:
            pass
        finally:
            conn.close()


def _world_swap_lock_key(world_id) -> int:
    """`world_swap_lock*` のキー導出。`world_lock` の鍵とは別の文字列から作る（別の名前空間）。"""
    return int.from_bytes(hashlib.sha1(f"swap:{_KB_ID}:{world_id}".encode("utf-8")).digest()[:8],
                          "big", signed=True)


@contextlib.contextmanager
def _advisory(key: int, *, shared: bool, timeout_ms: int | None):
    """session-level advisory lock の共通部（専用接続・autocommit）。`timeout_ms` 超過は `LockNotAvailable`（最小 1ms にクランプ＝0 は無制限待ち）。"""
    _ensure()
    conn = psycopg.connect(_dsn(), autocommit=True)
    sfx = "_shared" if shared else ""
    try:
        if timeout_ms is not None:
            conn.execute(f"SET lock_timeout = '{max(1, int(timeout_ms))}ms'")
        conn.execute(f"SELECT pg_advisory_lock{sfx}(%s)", (key,))
        yield
    finally:
        try:
            conn.execute(f"SELECT pg_advisory_unlock{sfx}(%s)", (key,))
        except Exception:
            pass
        finally:
            conn.close()


def world_swap_lock(world_id, *, timeout_ms: int | None = None):
    """資料フォルダの参照先・派生物の世代を入れ替える操作（rebind／削除）が排他で取るロック。
    lock 順序は必ず ``world_registry_lock -> world_lock -> world_swap_lock``（逆順の経路は作らない）。取り込み（run/sync 等）は取らない。
    """
    return _advisory(_world_swap_lock_key(world_id), shared=False, timeout_ms=timeout_ms)


def world_swap_lock_shared(world_id, *, timeout_ms: int | None = None):
    """原本の配信・文書一覧など、root と台帳の世代が揃っている間だけ読みたい処理が共有で取るロック。
    取り込み中も待たない（rebind／削除の最中だけ待つ）。`timeout_ms` 超過は `LockNotAvailable`。他のロックを取ってからこれを取る側にはならない（読み取り側は本ロックだけを持つ）。
    """
    return _advisory(_world_swap_lock_key(world_id), shared=True, timeout_ms=timeout_ms)


# `world_registry_lock` 専用の鍵は 2 引数形（classid+key）にして、`_world_lock_key`（1 引数形）とは別の名前空間にする。world_id="world-registry" の `world_lock` と同じ鍵になる自己衝突を避ける。
_WORLD_REGISTRY_LOCK_CLASSID = 0x52454757  # "REGW" の ASCII 値由来の固定クラス ID。
_WORLD_REGISTRY_LOCK_KEY = 1


@contextlib.contextmanager
def world_registry_lock():
    """World 新規登録を全体で直列化する固定 Postgres advisory lock。登録件数の確認から行作成までを保護し、標準 MVP の「登録元フォルダは全体で 1 本」をプロセスをまたいで守る。
    lock 順序は必ず ``world_registry_lock -> world_lock``（逆順の経路は作らない）。
    """
    _ensure()
    conn = psycopg.connect(_dsn(), autocommit=True)  # session-level lock（world_lock と同じ方式）。
    try:
        conn.execute("SELECT pg_advisory_lock(%s, %s)",
                     (_WORLD_REGISTRY_LOCK_CLASSID, _WORLD_REGISTRY_LOCK_KEY))
        yield
    finally:
        # unlock は best-effort（session-level lock は接続 close で必ず解放される）。
        try:
            conn.execute("SELECT pg_advisory_unlock(%s, %s)",
                         (_WORLD_REGISTRY_LOCK_CLASSID, _WORLD_REGISTRY_LOCK_KEY))
        except Exception:
            pass
        finally:
            conn.close()


@contextlib.contextmanager
def workspace_file_lock(uid: str, rel_path: str):
    """(uid, rel_path) 単位の Postgres advisory lock（upload と sweep が同じ物理パスを同時に操作しないよう直列化する）。world_lock と同じ方式（session-level・autocommit）。"""
    _ensure()
    key = int.from_bytes(
        hashlib.sha1(f"wsfile:{uid}:{rel_path}".encode("utf-8")).digest()[:8],
        "big", signed=True,
    )
    conn = psycopg.connect(_dsn(), autocommit=True)
    try:
        conn.execute("SELECT pg_advisory_lock(%s)", (key,))
        yield
    finally:
        try:  # unlock は best-effort。
            conn.execute("SELECT pg_advisory_unlock(%s)", (key,))
        except Exception:
            pass
        finally:
            conn.close()


# DB の定義を流す接続で、表のロックを待つ時間の上限。advisory lock の待ちと文の実行の時間には付けない。
_SCHEMA_TABLE_LOCK_TIMEOUT_MS = 30_000
_SCHEMA_LOCK_TIMEOUT_MESSAGE = ("DB の定義を変える途中で、表のロックが取れずに止まりました。"
                                "旧の版のプロセス（アプリ・ワーカー）が残っていないか確かめてください。")


class SchemaLockTimeout(RuntimeError):
    """DB の定義を流す途中で、表のロックの待ちが上限を超えた。変更は戻してある。"""


def init_schema(*, connect_timeout: float | None = None) -> None:
    """会話/メッセージ表などのスキーマを冪等作成する。
    DDL 全文実行を `pg_advisory_lock`（固定キー・別 autocommit 接続・unlock は best-effort）で直列化する。`_SCHEMA` の DDL は毎起動・全文冪等実行する（適用済みスキップはしない）。
    ロック内で DDL を実行した後、`schema_version` に記録専用のスタンプ（コード側スキーマのハッシュ＋適用時刻）を打つ（直近行と同じハッシュなら INSERT しない）。
    `connect_timeout`（省略可・既定 None＝`_INIT_CONNECT_TIMEOUT`＝固定 5 秒）: `_ensure()` 経由で呼び出し元が残り時間ベースの接続タイムアウトを渡す場合に使う。bound するのは接続確立の待ちだけで、DDL 実行自体（`statement_timeout`）は無期限のまま。整数秒へ切り上げ・最小 1 秒でクランプする。
    本関数は 2 回接続する（lock 用・DDL 用）。`connect_timeout` 指定時は 1 つの絶対期限を共有し、DDL 用接続には lock 用接続の確立＋`pg_advisory_lock` 待ちで経過した分を差し引いた残りを渡す。残りが 0 以下なら DDL 用接続を開始せず `TimeoutError` を送出する（advisory lock の unlock/close は `finally` で行う）。
    """
    global _inited
    absolute_deadline = (time.monotonic() + connect_timeout) if connect_timeout is not None else None
    ct = max(1, math.ceil(connect_timeout)) if connect_timeout is not None else _INIT_CONNECT_TIMEOUT
    key = int.from_bytes(hashlib.sha1(f"schema:{_KB_ID}".encode("utf-8")).digest()[:8],
                         "big", signed=True)
    # PG に到達できないとき接続待ちが無期限になるのを避けるため、接続確立にだけ上限を付ける（未認証の /healthz からも呼ばれる）。`statement_timeout` は付けない（DDL 全文実行は遅いディスクで時間がかかりうる）。
    lock_conn = psycopg.connect(_dsn(), autocommit=True,  # session-level lock（tx に縛らない）。
                                connect_timeout=ct)
    try:
        lock_conn.execute("SELECT pg_advisory_lock(%s)", (key,))
        if absolute_deadline is not None:
            remaining = absolute_deadline - time.monotonic()
            if remaining <= 0:
                # lock 用接続の確立＋`pg_advisory_lock` 待ちで予算を使い切った場合は DDL 用の新規接続を試みない（`finally` で lock_conn の unlock/close は行う）。
                raise TimeoutError("init_schema: budget exhausted before DDL connection")
            ct = max(1, math.ceil(remaining))
        with _connect(connect_timeout=ct) as c:
            # ① 表のロックの待ちだけに上限 ② 旧の版のデータなら承認待ちの値を作る ③ 定義を流す ④ 承認待ちを書く（既にあれば触らない）
            c.execute(f"SET LOCAL lock_timeout = '{int(_SCHEMA_TABLE_LOCK_TIMEOUT_MS)}ms'")
            try:
                review = external_send.initial_value(c) if external_send.is_legacy_db(c) else None
                for stmt in _SCHEMA:
                    c.execute(stmt)
            except psycopg.errors.LockNotAvailable as exc:
                _log.error("%s", _SCHEMA_LOCK_TIMEOUT_MESSAGE)
                raise SchemaLockTimeout(_SCHEMA_LOCK_TIMEOUT_MESSAGE) from exc
            if review is not None:
                c.execute("INSERT INTO system_settings (key, value, updated_by) VALUES (%s, %s, 'system') "
                          "ON CONFLICT (key) DO NOTHING", (external_send.KEY, Json(review)))
            row = c.execute(
                "SELECT schema_hash FROM schema_version ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row is None or row["schema_hash"] != _SCHEMA_HASH:
                c.execute("INSERT INTO schema_version (schema_hash) VALUES (%s)", (_SCHEMA_HASH,))
    finally:
        # unlock は best-effort。
        try:
            lock_conn.execute("SELECT pg_advisory_unlock(%s)", (key,))
        except Exception:
            pass
        finally:
            lock_conn.close()
    _inited = True
    # readiness をブロックしない別経路で idx_messages_created_at を構築する（DB 不達等は関数内で握る）。
    _ensure_messages_created_at_index_background()


def schema_ready() -> bool:
    """スキーマ適用が完了しているか（`_inited` を返す）。`/healthz` の readiness 判定に使う。"""
    return _inited


def _ensure(connect_timeout: float | None = None) -> None:
    """未初期化（`_inited=False`）なら `init_schema()` を実行する。`connect_timeout`（省略可）は未初期化時にだけ `init_schema()` へ転送する。"""
    if not _inited:
        init_schema(connect_timeout=connect_timeout)

