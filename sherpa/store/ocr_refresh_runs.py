"""OCR の作り直しの回（refresh run）の行を積む・取る・延ばす・進める・終える。
設計: docs/design/data.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

import re
import uuid
from typing import Any

from .db import _connect, _ensure
from .ocr_jobs import _profile_filter, _relative_path, _retire_other_profile_work, _tagged_hash, _world_id


_GENERATION_RE = re.compile(r"^[0-9a-f]{64}$")


def _generation_id(value: str) -> str:
    generation = value.strip().lower()
    if _GENERATION_RE.fullmatch(generation) is None:
        raise ValueError("invalid canonical generation id")
    return generation


def enqueue_refresh_run(
    world: str,
    canonical_generation_id: str,
    engine_profile_hash: str,
    *,
    force: bool = False,
    max_attempts: int = 3,
) -> dict[str, Any]:
    """route manifest展開をworkerへ委譲する小さな永続runを冪等enqueueする。

    通常の重複呼出しは既存runをそのまま返す。明示的な``force``はterminal runだけを先頭から
    再queueし、処理中runのleaseやcursorは奪わない。
    同じtransactionで、このworldの現行でないprofileの未着手の仕事を終端する（``retire_other_profile_work``）。
    """
    selected_world = _world_id(world)
    generation = _generation_id(canonical_generation_id)
    profile = _tagged_hash(engine_profile_hash)
    if max_attempts <= 0:
        raise ValueError("max_attempts must be positive")
    _ensure()
    with _connect() as connection:
        _retire_other_profile_work(connection, profile, selected_world)
        inserted = connection.execute(
            "INSERT INTO ocr_refresh_runs (world, canonical_generation_id, engine_profile_hash, max_attempts) "
            "VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING *",
            (selected_world, generation, profile, max_attempts),
        ).fetchone()
        if inserted is not None:
            return inserted
        existing = connection.execute(
            "SELECT * FROM ocr_refresh_runs WHERE world=%s AND canonical_generation_id=%s "
            "AND engine_profile_hash=%s FOR UPDATE",
            (selected_world, generation, profile),
        ).fetchone()
        if existing is None:  # pragma: no cover - unique row disappeared inside one transaction
            raise RuntimeError("OCR refresh run disappeared")
        if not force or existing["status"] not in {"completed", "failed", "cancelled"}:
            return existing
        return connection.execute(
            "UPDATE ocr_refresh_runs SET status='queued', attempts=0, max_attempts=%s, cursor_rel_path=NULL, "
            "manifests_processed=0, selected_count=0, excluded_count=0, failed_binding_count=0, jobs_enqueued=0, "
            "lease_owner=NULL, lease_token=NULL, lease_expires_at=NULL, error_code=NULL, error_detail=NULL, "
            "finished_at=NULL, updated_at=now() WHERE id=%s RETURNING *",
            (max_attempts, existing["id"]),
        ).fetchone()


def lease_refresh_run(
    worker_id: str,
    *,
    lease_seconds: int = 90,
    world: str | None = None,
    engine_profile_hash: str | None = None,
) -> dict[str, Any] | None:
    """manifest展開runを1件leaseする。cursorは期限切れ回収時にも維持する。``engine_profile_hash``を渡すとその profile の run だけを取る。"""
    if not worker_id.strip() or lease_seconds <= 0:
        raise ValueError("worker_id and positive lease_seconds are required")
    token = uuid.uuid4().hex
    world_clause = " AND world=%s" if world is not None else ""
    profile_clause, profile_params = _profile_filter(engine_profile_hash)
    world_clause += profile_clause
    params: list[Any] = []
    if world is not None:
        params.append(_world_id(world))
    params.extend(profile_params)
    params.extend([worker_id.strip(), token, lease_seconds])
    _ensure()
    with _connect() as connection:
        connection.execute(
            "UPDATE ocr_refresh_runs SET status='failed', error_code=COALESCE(error_code,'lease_expired'), "
            "error_detail=COALESCE(error_detail,'refresh lease expired after final attempt'), "
            "lease_owner=NULL, lease_token=NULL, lease_expires_at=NULL, updated_at=now(), finished_at=now() "
            "WHERE status='leased' AND lease_expires_at<=now() AND attempts>=max_attempts"
        )
        if engine_profile_hash is not None:
            _retire_other_profile_work(connection, _tagged_hash(engine_profile_hash), None)
        return connection.execute(
            "WITH candidate AS (SELECT id FROM ocr_refresh_runs WHERE "
            "(status='queued' OR (status='leased' AND lease_expires_at<=now())) AND attempts<max_attempts" +
            world_clause + " "
            "ORDER BY updated_at, id FOR UPDATE SKIP LOCKED LIMIT 1) "
            "UPDATE ocr_refresh_runs AS run SET status='leased', attempts=run.attempts+1, lease_owner=%s, "
            "lease_token=%s, lease_expires_at=now() + (%s * interval '1 second'), updated_at=now() "
            "FROM candidate WHERE run.id=candidate.id RETURNING run.*",
            params,
        ).fetchone()


def renew_refresh_run(run_id: int, lease_token: str, *, lease_seconds: int = 90) -> bool:
    if lease_seconds <= 0 or not lease_token:
        raise ValueError("valid refresh lease is required")
    _ensure()
    with _connect() as connection:
        row = connection.execute(
            "UPDATE ocr_refresh_runs SET lease_expires_at=now() + (%s * interval '1 second'), updated_at=now() "
            "WHERE id=%s AND status='leased' AND lease_token=%s AND lease_expires_at>now() RETURNING id",
            (lease_seconds, run_id, lease_token),
        ).fetchone()
    return row is not None


def update_refresh_run_progress(
    run_id: int,
    lease_token: str,
    *,
    cursor_rel_path: str,
    selected_delta: int,
    excluded_delta: int,
    failed_binding_delta: int,
    jobs_delta: int,
    lease_seconds: int = 90,
) -> bool:
    """1 manifestのjob投入と同じ順序でcursor/counterを永続化し、同時にleaseを更新する。"""
    cursor = _relative_path(cursor_rel_path)
    deltas = (selected_delta, excluded_delta, failed_binding_delta, jobs_delta)
    if any(value < 0 for value in deltas) or lease_seconds <= 0 or not lease_token:
        raise ValueError("invalid OCR refresh progress")
    _ensure()
    with _connect() as connection:
        row = connection.execute(
            "UPDATE ocr_refresh_runs SET cursor_rel_path=%s, manifests_processed=manifests_processed+1, "
            "selected_count=selected_count+%s, excluded_count=excluded_count+%s, "
            "failed_binding_count=failed_binding_count+%s, jobs_enqueued=jobs_enqueued+%s, "
            "lease_expires_at=now() + (%s * interval '1 second'), updated_at=now() "
            "WHERE id=%s AND status='leased' AND lease_token=%s AND lease_expires_at>now() RETURNING id",
            (cursor, *deltas, lease_seconds, run_id, lease_token),
        ).fetchone()
    return row is not None


def complete_refresh_run(run_id: int, lease_token: str) -> dict[str, Any] | None:
    _ensure()
    with _connect() as connection:
        return connection.execute(
            "UPDATE ocr_refresh_runs SET status='completed', lease_owner=NULL, lease_token=NULL, "
            "lease_expires_at=NULL, error_code=NULL, error_detail=NULL, updated_at=now(), finished_at=now() "
            "WHERE id=%s AND status='leased' AND lease_token=%s AND lease_expires_at>now() RETURNING *",
            (run_id, lease_token),
        ).fetchone()


def fail_refresh_run(
    run_id: int,
    lease_token: str,
    *,
    error_code: str,
    error_detail: str | None = None,
    retryable: bool,
) -> dict[str, Any] | None:
    if not error_code.strip():
        raise ValueError("refresh error_code is required")
    _ensure()
    with _connect() as connection:
        return connection.execute(
            "UPDATE ocr_refresh_runs SET "
            "status=CASE WHEN %s AND attempts<max_attempts THEN 'queued' ELSE 'failed' END, "
            "lease_owner=NULL, lease_token=NULL, lease_expires_at=NULL, error_code=%s, error_detail=%s, "
            "updated_at=now(), finished_at=CASE WHEN %s AND attempts<max_attempts THEN NULL ELSE now() END "
            "WHERE id=%s AND status='leased' AND lease_token=%s AND lease_expires_at>now() RETURNING *",
            (retryable, error_code.strip(), error_detail, retryable, run_id, lease_token),
        ).fetchone()


def pause_refresh_run(
    run_id: int,
    lease_token: str,
    *,
    error_code: str,
    error_detail: str | None = None,
) -> dict[str, Any] | None:
    """停止（切・ワーカー停止）でrunをqueuedへ戻す。leaseで増えたattemptsを戻し、cursorは保つ。"""
    if not error_code.strip():
        raise ValueError("refresh error_code is required")
    _ensure()
    with _connect() as connection:
        return connection.execute(
            "UPDATE ocr_refresh_runs SET status='queued', attempts=GREATEST(attempts-1, 0), "
            "lease_owner=NULL, lease_token=NULL, lease_expires_at=NULL, error_code=%s, error_detail=%s, "
            "updated_at=now(), finished_at=NULL "
            "WHERE id=%s AND status='leased' AND lease_token=%s RETURNING *",
            (error_code.strip(), error_detail, run_id, lease_token),
        ).fetchone()


def mark_refresh_run_stale(run_id: int, lease_token: str) -> dict[str, Any] | None:
    _ensure()
    with _connect() as connection:
        return connection.execute(
            "UPDATE ocr_refresh_runs SET status='cancelled', lease_owner=NULL, lease_token=NULL, "
            "lease_expires_at=NULL, error_code='stale_generation', "
            "error_detail='Canonical generation is no longer active', updated_at=now(), finished_at=now() "
            "WHERE id=%s AND status='leased' AND lease_token=%s AND lease_expires_at>now() RETURNING *",
            (run_id, lease_token),
        ).fetchone()
