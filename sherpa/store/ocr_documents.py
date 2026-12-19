"""OCR の文書ごとの状態（`ocr_documents`）: 公開が要るかの判定・公開の材料・公開の記録・文書ごとの lock・進み具合の数。
設計: docs/design/data.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

import contextlib
import hashlib
from collections.abc import Callable, Iterable, Iterator
from typing import Any

import psycopg

from .db import _connect, _connect_bounded, _dsn, _ensure, _ensure_unless_bounded
from .ocr_jobs import _progressable_work, _relative_path, _tagged_hash, _world_id


# 文書ごとの公開の lock の第 1 引数。`db.py`・`replace_rows.py` の他の 2 引数形の lock と重ならない固定値
DOCUMENT_LOCK_NS = 0x4F435244

# 状態の台本・レポート・知らせが数える条件と、公開の判定の条件（別名は仕事の行が job・文書ごとの状態の行が doc）。
# 守ること: `scripts/ocr/ocr_report.sh` は同じ式を写して使う。式を変えたら写しも同じに変える。
READING_LEFT = _progressable_work("job")
# その文書に、文書自身の設定の進められる仕事が無い
_NO_READING_LEFT = (
    "NOT EXISTS (SELECT 1 FROM ocr_jobs AS job "
    "WHERE job.world=doc.world AND job.source_rel_path=doc.source_rel_path "
    f"AND job.engine_profile_hash=doc.engine_profile_hash AND {READING_LEFT})"
)
AWAITING_PUBLICATION = f"doc.published_seq IS DISTINCT FROM doc.change_seq AND {_NO_READING_LEFT}"


def _document_lock_key(world: str, source_rel_path: str) -> int:
    digest = hashlib.sha1(f"{world}\0{source_rel_path}".encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big", signed=True)


@contextlib.contextmanager
def _lock_connection() -> Iterator[psycopg.Connection]:
    _ensure()
    connection = psycopg.connect(_dsn(), autocommit=True)
    try:
        yield connection
    finally:
        connection.close()


@contextlib.contextmanager
def _held(connection: psycopg.Connection, world: str, source_rel_path: str) -> Iterator[None]:
    key = _document_lock_key(_world_id(world), _relative_path(source_rel_path))
    connection.execute("SELECT pg_advisory_lock(%s, %s)", (DOCUMENT_LOCK_NS, key))
    try:
        yield
    finally:
        try:
            connection.execute("SELECT pg_advisory_unlock(%s, %s)", (DOCUMENT_LOCK_NS, key))
        except Exception:
            pass


@contextlib.contextmanager
def document_lock(world: str, source_rel_path: str) -> Iterator[None]:
    """同じ文書の公開を直列化する DB の lock を、with の間だけ専用の接続で持つ。"""
    with _lock_connection() as connection, _held(connection, world, source_rel_path):
        yield


@contextlib.contextmanager
def document_locks(world: str) -> Iterator[Callable[[str], contextlib.AbstractContextManager[None]]]:
    """`document_lock` と同じ文書ごとの lock を、1 本の専用の接続で 1 文書ずつ取る道具を with の間だけ渡す（`lock(rel)` を with で使う）。"""
    with _lock_connection() as connection:
        yield lambda source_rel_path: _held(connection, world, source_rel_path)


def needs_publication(world: str, source_rel_path: str, *, engine_profile_hash: str) -> bool:
    """その文書が今の設定で公開を要するか（文書の設定が今のもので、仕事の行が公開の後に変わり、進められる仕事が無い）。"""
    _ensure()
    with _connect() as connection:
        row = connection.execute(
            "SELECT 1 AS hit FROM ocr_documents AS doc WHERE doc.world=%s AND doc.source_rel_path=%s "
            f"AND doc.engine_profile_hash=%s AND {AWAITING_PUBLICATION}",
            (_world_id(world), _relative_path(source_rel_path), _tagged_hash(engine_profile_hash)),
        ).fetchone()
    return row is not None


def publication_material(world: str, source_rel_path: str, *, engine_profile_hash: str) -> dict[str, Any] | None:
    """公開の材料を返す。行が無ければ None。

    `rows` はその文書の今の中身のハッシュ・今の設定の成功した行（`result_observation_set_hash, id` の順）。
    `change_seq` は行を読む前に読んだ値で、`failed_inputs` は同じ範囲の失敗した行の数。`published_hash` は前回の公開の値。
    """
    selected_world, rel, profile = _world_id(world), _relative_path(source_rel_path), _tagged_hash(engine_profile_hash)
    _ensure()
    with _connect() as connection:
        document = connection.execute(
            "SELECT change_seq, published_seq, published_hash, source_content_hash FROM ocr_documents "
            "WHERE world=%s AND source_rel_path=%s", (selected_world, rel),
        ).fetchone()
        if document is None:
            return None
        scope = (selected_world, rel, document["source_content_hash"], profile)
        rows = connection.execute(
            "SELECT * FROM ocr_jobs WHERE world=%s AND source_rel_path=%s AND source_content_hash=%s "
            "AND engine_profile_hash=%s AND status='succeeded' AND result_payload IS NOT NULL "
            "AND result_observation_set_hash IS NOT NULL ORDER BY result_observation_set_hash COLLATE \"C\", id", scope,
        ).fetchall()
        failed = connection.execute(
            "SELECT count(*) AS count FROM ocr_jobs WHERE world=%s AND source_rel_path=%s "
            "AND source_content_hash=%s AND engine_profile_hash=%s AND status='failed'", scope,
        ).fetchone()
    return {
        "change_seq": int(document["change_seq"]),
        "published_seq": document["published_seq"],
        "published_hash": document["published_hash"],
        "source_content_hash": document["source_content_hash"],
        "failed_inputs": int(failed["count"]),
        "rows": rows,
    }


_STATE_COLUMNS = ("source_rel_path, change_seq, published_seq, published_hash, source_content_hash, "
                  "engine_profile_hash")


def publication_state(world: str, source_rel_path: str) -> dict[str, Any] | None:
    """文書ごとの状態の行の公開の値（仕事の行は読まない）。行が無ければ None。"""
    _ensure()
    with _connect() as connection:
        return connection.execute(
            f"SELECT {_STATE_COLUMNS} FROM ocr_documents WHERE world=%s AND source_rel_path=%s",
            (_world_id(world), _relative_path(source_rel_path)),
        ).fetchone()


def published_documents(world: str) -> list[dict[str, Any]]:
    """その資料フォルダの、今の中身で公開が済んでいる文書の公開の値（名前の順）。"""
    _ensure()
    with _connect() as connection:
        return connection.execute(
            f"SELECT {_STATE_COLUMNS} FROM ocr_documents WHERE world=%s AND published_seq = change_seq "
            "AND published_hash IS NOT NULL ORDER BY source_rel_path", (_world_id(world),),
        ).fetchall()


def pending_documents(world: str, *, connect_timeout: float, statement_timeout_ms: int) -> list[str]:
    """その資料フォルダで、仕事の行が変わった後の公開がまだの文書（OCR が済んでいない画像を持つ文書）の一覧。
    プールを使わない上限付きの接続で読み、スキーマの初期化はしない。
    """
    with _connect_bounded(connect_timeout, statement_timeout_ms) as connection:
        rows = connection.execute(
            "SELECT source_rel_path FROM ocr_documents WHERE world=%s AND published_seq IS DISTINCT FROM change_seq",
            (_world_id(world),),
        ).fetchall()
    return [str(row["source_rel_path"]) for row in rows]


def record_publication(
    world: str, source_rel_path: str, *, change_seq: int, published_hash: str, failed_inputs: int,
) -> bool:
    """`change_seq` が読んだ値のままのときだけ公開を記録する。変わっていたら何も書かず False。"""
    if failed_inputs < 0:
        raise ValueError("failed_inputs must not be negative")
    _ensure()
    with _connect() as connection:
        row = connection.execute(
            "UPDATE ocr_documents SET published_seq=%s, published_hash=%s, published_at=now(), "
            "failed_inputs=%s, updated_at=now() WHERE world=%s AND source_rel_path=%s AND change_seq=%s "
            "RETURNING world",
            (change_seq, _tagged_hash(published_hash), failed_inputs,
             _world_id(world), _relative_path(source_rel_path), change_seq),
        ).fetchone()
    return row is not None


def touch_document(world: str, source_rel_path: str) -> None:
    """公開できなかった文書の `updated_at` だけを今の時刻に進める（拾い直しの後ろへ回す。`change_seq` は進めない）。"""
    _ensure()
    with _connect() as connection:
        connection.execute(
            "UPDATE ocr_documents SET updated_at=now() WHERE world=%s AND source_rel_path=%s",
            (_world_id(world), _relative_path(source_rel_path)),
        )


def list_unpublished_documents(*, engine_profile_hash: str, limit: int = 10) -> list[dict[str, Any]]:
    """今の設定で公開が要る文書を、古く変わった順に `limit` 件まで返す（手すきのときの拾い直し用）。"""
    if limit <= 0 or limit > 1000:
        raise ValueError("invalid unpublished document limit")
    profile = _tagged_hash(engine_profile_hash)
    _ensure()
    with _connect() as connection:
        return connection.execute(
            "SELECT doc.world, doc.source_rel_path, doc.engine_profile_hash FROM ocr_documents AS doc "
            f"WHERE doc.engine_profile_hash=%s AND {AWAITING_PUBLICATION} "
            "ORDER BY doc.updated_at, doc.world, doc.source_rel_path LIMIT %s",
            (profile, limit),
        ).fetchall()


def settled_documents(world: str, source_rel_paths: Iterable[str], *, engine_profile_hash: str) -> set[str]:
    """渡した文書のうち、今の設定の仕事が全部終わり公開も済んでいるものを返す。

    その資料フォルダに進められる展開の回が残っている間は、どの文書も返さない。
    """
    selected_world, profile = _world_id(world), _tagged_hash(engine_profile_hash)
    rels = sorted({_relative_path(rel) for rel in source_rel_paths})
    if not rels:
        return set()
    _ensure()
    with _connect() as connection:
        refreshing = connection.execute(
            "SELECT 1 AS hit FROM ocr_refresh_runs AS run WHERE run.world=%s AND run.engine_profile_hash=%s "
            f"AND {_progressable_work('run')} LIMIT 1", (selected_world, profile),
        ).fetchone()
        if refreshing is not None:
            return set()
        rows = connection.execute(
            "SELECT doc.source_rel_path FROM ocr_documents AS doc WHERE doc.world=%s "
            "AND doc.source_rel_path = ANY(%s) AND doc.engine_profile_hash=%s "
            f"AND doc.published_seq = doc.change_seq AND {_NO_READING_LEFT}",
            (selected_world, rels, profile),
        ).fetchall()
    return {str(row["source_rel_path"]) for row in rows}


def progress_counts(
    world: str, *, connect_timeout: float | None = None, statement_timeout_ms: int | None = None,
) -> dict[str, Any]:
    """資料フォルダの OCR の進み具合の数（状態の台本と知らせが使う）。

    `reading_jobs`・`reading_documents`＝読み取りの残り（進められる仕事とその文書）、`processed`・`failed`＝成功・失敗した仕事、
    `awaiting_publication`＝公開待ちの文書、`updated_at`＝仕事の行の最後の更新。
    `connect_timeout`・`statement_timeout_ms` を渡すとプールを使わない専用接続で読み、サーバー側の `statement_timeout` で打ち切る。
    """
    _ensure_unless_bounded(connect_timeout, statement_timeout_ms)
    with _connect_bounded(connect_timeout, statement_timeout_ms) as connection:
        row = connection.execute(
            "SELECT "
            f"(SELECT count(*) FROM ocr_jobs AS job WHERE job.world=%(world)s AND {READING_LEFT}) AS reading_jobs, "
            "(SELECT count(DISTINCT job.source_rel_path) FROM ocr_jobs AS job "
            f" WHERE job.world=%(world)s AND {READING_LEFT}) AS reading_documents, "
            "(SELECT count(*) FROM ocr_jobs WHERE world=%(world)s AND status='succeeded') AS processed, "
            "(SELECT count(*) FROM ocr_jobs WHERE world=%(world)s AND status='failed') AS failed, "
            "(SELECT max(updated_at) FROM ocr_jobs WHERE world=%(world)s) AS updated_at, "
            f"count(*) FILTER (WHERE {AWAITING_PUBLICATION}) AS awaiting_publication "
            "FROM ocr_documents AS doc WHERE doc.world=%(world)s",
            {"world": _world_id(world)},
        ).fetchone()
    counts: dict[str, Any] = {name: int(row[name]) for name in (
        "reading_jobs", "reading_documents", "processed", "failed", "awaiting_publication",
    )}
    counts["updated_at"] = row["updated_at"]
    return counts


def list_tracked_documents(world: str) -> list[str]:
    """その資料フォルダで、文書ごとの状態の行か仕事の行がある文書の一覧（名前の順）。"""
    selected_world = _world_id(world)
    _ensure()
    with _connect() as connection:
        rows = connection.execute(
            "SELECT source_rel_path FROM ocr_documents WHERE world=%s "
            "UNION SELECT source_rel_path FROM ocr_jobs WHERE world=%s ORDER BY 1",
            (selected_world, selected_world),
        ).fetchall()
    return [str(row["source_rel_path"]) for row in rows]

