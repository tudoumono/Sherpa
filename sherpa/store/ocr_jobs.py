"""OCR補助観測worker用のPostgreSQL lease queueとWorld内結果cache。
設計: docs/design/data.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import asdict
from pathlib import PurePosixPath
from collections.abc import Sequence
from typing import Any

import psycopg
from psycopg.types.json import Json

from .db import _connect, _connect_bounded, _ensure
from .replace_rows import ReplaceRow, check_held_in


_SHA256_RE = re.compile(r"^(?:sha256:)?([0-9a-f]{64})$")


def _tagged_hash(value: str) -> str:
    match = _SHA256_RE.fullmatch(value.strip().lower())
    if match is None:
        raise ValueError("invalid sha256")
    return "sha256:" + match.group(1)


def _relative_path(value: str) -> str:
    path = PurePosixPath(value.replace("\\", "/"))
    if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("source path must be relative")
    return path.as_posix()


def _world_id(value: str) -> str:
    world = value.strip()
    if not world:
        raise ValueError("world is required")
    return world


def _profile_filter(engine_profile_hash: str | None) -> tuple[str, list[str]]:
    """現行 engine profile の行だけに絞る句と引数。None は絞らない。"""
    if engine_profile_hash is None:
        return "", []
    return " AND engine_profile_hash=%s", [_tagged_hash(engine_profile_hash)]


def _progressable_work(alias: str = "") -> str:
    """queued/leased のうち、将来の lease または現在の有効 lease で進みうる行の条件。"""
    prefix = f"{alias}." if alias else ""
    return (
        f"(({prefix}status='queued' AND {prefix}attempts<{prefix}max_attempts) OR "
        f"({prefix}status='leased' AND {prefix}lease_expires_at IS NOT NULL AND "
        f"({prefix}attempts<{prefix}max_attempts OR {prefix}lease_expires_at>now())))"
    )


# 今すぐ取り出せる行の条件と、急ぎの期限の中の行の条件（`lease_next`・急ぎがあるかの問い合わせが使う）。
LEASEABLE = (
    "((status='queued' AND available_at<=now()) OR (status='leased' AND lease_expires_at<=now())) "
    "AND attempts < max_attempts"
)
RUSHING = "rush_until IS NOT NULL AND rush_until > now() AND status IN ('queued','leased')"


def _job_values(
    *,
    world: str,
    source_rel_path: str,
    source_content_hash: str,
    route_manifest_hash: str,
    route_input: dict[str, Any],
    engine_profile_hash: str,
) -> tuple[str, str, str, str, str, dict[str, Any], str]:
    if not world.strip():
        raise ValueError("world is required")
    if not isinstance(route_input, dict) or route_input.get("status") != "selected":
        raise ValueError("only selected OCR route inputs can be enqueued")
    route_input_id = str(route_input.get("route_input_id") or "")
    if not route_input_id:
        raise ValueError("route_input_id is required")
    if route_input.get("input_kind") == "asset":
        _relative_path(str(route_input.get("asset_rel_path") or ""))
    elif route_input.get("input_kind") == "page_render":
        render = route_input.get("page_render")
        if not isinstance(render, dict) or not isinstance(render.get("page_1_based"), int):
            raise ValueError("page_render contract is required")
    else:
        raise ValueError("invalid OCR input kind")
    return (
        world.strip(), _relative_path(source_rel_path), _tagged_hash(source_content_hash),
        _tagged_hash(route_manifest_hash), route_input_id, route_input, _tagged_hash(engine_profile_hash),
    )


_BUMP_CHANGED = (
    "INSERT INTO ocr_documents AS doc (world, source_rel_path) "
    "SELECT DISTINCT world, source_rel_path FROM changed ORDER BY world, source_rel_path "
    "ON CONFLICT (world, source_rel_path) DO UPDATE SET change_seq=doc.change_seq+1, updated_at=now()"
)


def _bumped(update_sql: str, tail: str = "SELECT * FROM changed") -> str:
    """ocr_jobs を書き換える 1 文に、行が変わった文書の ocr_documents の change_seq を進める CTE を付ける。

    守ること: `update_sql` は `RETURNING` に world と source_rel_path を含める。
    """
    return f"WITH changed AS ({update_sql}), bumped AS ({_BUMP_CHANGED}) {tail}"


def _insert_job(connection, values, priority: int, max_attempts: int) -> dict[str, Any]:
    """仕事の行を積む（あれば優先度を上げ、入力の記述を今の振り分けの値にする）。返す行の `_inserted` は新しく入ったか。"""
    return connection.execute(
        "INSERT INTO ocr_jobs (world, source_rel_path, source_content_hash, "
        "route_manifest_hash, route_input_id, route_input, engine_profile_hash, priority, max_attempts) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT (world, source_rel_path, source_content_hash, route_input_id, engine_profile_hash) DO UPDATE SET "
        "priority=GREATEST(ocr_jobs.priority, EXCLUDED.priority), route_input=EXCLUDED.route_input, updated_at=now() "
        "RETURNING *, (xmax = 0) AS _inserted",
        (*values[:5], Json(values[5]), values[6], priority, max_attempts),
    ).fetchone()


def _reconcile_document(
    connection, world: str, source_rel_path: str, source_content_hash: str, engine_profile_hash: str,
    prepared: list, max_attempts: int,
) -> list[dict]:
    """1 文書の仕事の行を今の振り分けに合わせ、文書ごとの状態の行を今の値にする。"""
    # ① 中身のハッシュが違う行・今の振り分けに無い入力の行を消す（期限内の lease の行と、ほかの設定の行は残す）
    # ② 選ばれた入力を積む（ある行は入力の記述を今の値にする）
    # ③ 文書ごとの状態の行を今の値にし、何か変わった・入力の記述が変わった・行が無かったなら change_seq を進める
    removed = connection.execute(
        "DELETE FROM ocr_jobs WHERE world=%s AND source_rel_path=%s AND engine_profile_hash=%s "
        "AND (source_content_hash<>%s OR NOT (route_input_id = ANY(%s))) "
        "AND NOT (status='leased' AND COALESCE(lease_expires_at>now(), false))",
        (world, source_rel_path, engine_profile_hash, source_content_hash,
         [values[4] for values, _ in prepared]),
    ).rowcount
    before = {row["route_input_id"]: row["route_input"] for row in connection.execute(
        "SELECT route_input_id, route_input FROM ocr_jobs WHERE world=%s AND source_rel_path=%s "
        "AND source_content_hash=%s AND engine_profile_hash=%s",
        (world, source_rel_path, source_content_hash, engine_profile_hash),
    ).fetchall()}
    relocated = any(values[4] in before and before[values[4]] != values[5] for values, _ in prepared)
    rows = [_insert_job(connection, values, priority, max_attempts) for values, priority in prepared]
    inserted = [bool(row.pop("_inserted")) for row in rows]
    _upsert_document(connection, world, source_rel_path, source_content_hash, engine_profile_hash,
                     changed=bool(removed) or any(inserted) or relocated)
    return rows


def _upsert_document(
    connection, world: str, source_rel_path: str, source_content_hash: str, engine_profile_hash: str, *, changed: bool,
) -> None:
    """文書ごとの状態の行を今の値にし、`changed` か中身のハッシュ・設定が変わったなら change_seq を進める（無ければ作る）。"""
    connection.execute(
        "INSERT INTO ocr_documents AS doc (world, source_rel_path, source_content_hash, engine_profile_hash) "
        "VALUES (%s,%s,%s,%s) ON CONFLICT (world, source_rel_path) DO UPDATE SET "
        "change_seq=doc.change_seq + CASE WHEN %s "
        " OR doc.source_content_hash IS DISTINCT FROM EXCLUDED.source_content_hash "
        " OR doc.engine_profile_hash IS DISTINCT FROM EXCLUDED.engine_profile_hash THEN 1 ELSE 0 END, "
        "source_content_hash=EXCLUDED.source_content_hash, engine_profile_hash=EXCLUDED.engine_profile_hash, "
        "updated_at=now()",
        (world, source_rel_path, source_content_hash, engine_profile_hash, changed),
    )


def manifest_job_values(world: str, manifest: Any, engine_profile_hash: str, priority_bonus: int = 0) -> list[tuple]:
    """振り分けの一覧の選ばれた入力ごとに、仕事の行の値と優先度（``decision.priority + priority_bonus``）の組を返す。"""
    prepared = []
    for decision in manifest.decisions:
        if decision.status != "selected":
            continue
        prepared.append((_job_values(
            world=_world_id(world), source_rel_path=_relative_path(manifest.source_rel_path),
            source_content_hash=_tagged_hash(manifest.source_content_hash),
            route_manifest_hash=manifest.route_manifest_hash,
            route_input=asdict(decision), engine_profile_hash=_tagged_hash(engine_profile_hash),
        ), decision.priority + priority_bonus))
    return prepared


def enqueue_manifest_jobs(
    world: str,
    manifest: Any,
    *,
    engine_profile_hash: str,
    max_attempts: int = 3,
    refresh_run: tuple[int, str] | None = None,
    priority_bonus: int = 0,
) -> list[dict] | None:
    """OCRRouteManifest の selected 入力を冪等に積み、その文書の古い行（中身のハッシュ違い・振り分けに無い入力）を消す。

    ``priority_bonus`` は読む順の加点（``ocr_priority.bonus``）。各入力の ``decision.priority`` に足して積む。

    `refresh_run`（run_id, lease_token）を渡すと、その refresh run が期限内の leased のまま存在することを
    行ロック（FOR SHARE）で確かめた同一transactionでjobを積む。`purge_world` は先に run 行を
    DELETE するため、削除と競合しても削除後にjobが残らない。run が無ければ何も積まず None を返す。
    推論の結果の取り置き（`ocr_result_cache`）は消さない。
    """
    selected_world = _world_id(world)
    source_rel_path = _relative_path(manifest.source_rel_path)
    content_hash = _tagged_hash(manifest.source_content_hash)
    profile = _tagged_hash(engine_profile_hash)
    prepared = manifest_job_values(selected_world, manifest, profile, priority_bonus)
    _ensure()
    with _connect() as connection:
        if refresh_run is not None:
            held = connection.execute(
                "SELECT id FROM ocr_refresh_runs WHERE id=%s AND world=%s AND status='leased' "
                "AND lease_token=%s AND lease_expires_at>now() FOR SHARE",
                (refresh_run[0], selected_world, refresh_run[1]),
            ).fetchone()
            if held is None:
                return None
        return _reconcile_document(
            connection, selected_world, source_rel_path, content_hash, profile, prepared, max_attempts,
        )


def lease_next(
    worker_id: str,
    *,
    lease_seconds: int = 900,
    world: str | None = None,
    engine_profile_hash: str | None = None,
) -> dict | None:
    """急ぎの行を先に、無ければ優先度順に1件leaseする。期限切れleaseはattemptを増やして別workerが回収できる。

    ``engine_profile_hash``を渡すと、その profile の job だけを取る（別 profile の job に先を塞がれない）。
    """
    if not worker_id.strip() or lease_seconds <= 0:
        raise ValueError("worker_id and positive lease_seconds are required")
    token = uuid.uuid4().hex
    world_clause = " AND world=%s" if world is not None else ""
    profile_clause, profile_params = _profile_filter(engine_profile_hash)
    world_clause += profile_clause
    filter_params: list[Any] = []
    if world is not None:
        filter_params.append(world)
    filter_params.extend(profile_params)
    _ensure()
    with _connect() as connection:
        if engine_profile_hash is not None:
            _retire_other_profile_work(connection, _tagged_hash(engine_profile_hash), None)
        # 最終attemptのworkerがcrashしたjobは、期限切れ後もleasedのまま永久保留にしない。
        connection.execute(_bumped(
            "UPDATE ocr_jobs SET status='failed', error_code='lease_expired', "
            "error_detail='lease expired after final attempt' || COALESCE(' (previous: ' || error_code || ')', ''), "
            "lease_owner=NULL, lease_token=NULL, lease_expires_at=NULL, updated_at=now(), finished_at=now() "
            "WHERE status='leased' AND lease_expires_at<=now() AND attempts>=max_attempts "
            "RETURNING world, source_rel_path", "SELECT 1",
        ))
        # ① 急ぎの期限を過ぎていない行を頼んだ順に 1 件 ② 無ければ優先度の順に 1 件（1 つの文で取る）
        # 守ること: ① も ② と同じ取り出しの条件を全部満たす行だけを取る。
        leaseable = f" FROM ocr_jobs WHERE {LEASEABLE}" + world_clause
        return connection.execute(
            "WITH rush AS ("
            " SELECT id" + leaseable + f" AND {RUSHING}"
            " ORDER BY rush_at, id FOR UPDATE SKIP LOCKED LIMIT 1"
            "), ordinary AS ("
            " SELECT id" + leaseable + " AND NOT EXISTS (SELECT 1 FROM rush)"
            " ORDER BY priority DESC, available_at, id FOR UPDATE SKIP LOCKED LIMIT 1"
            "), candidate AS (SELECT id FROM rush UNION ALL SELECT id FROM ordinary"
            ") UPDATE ocr_jobs AS job SET status='leased', attempts=job.attempts+1, "
            "lease_owner=%s, lease_token=%s, lease_expires_at=now() + (%s * interval '1 second'), "
            "updated_at=now() FROM candidate WHERE job.id=candidate.id RETURNING job.*",
            [*filter_params, *filter_params, worker_id.strip(), token, lease_seconds],
        ).fetchone()


def renew_lease(job_id: int, lease_token: str, *, lease_seconds: int = 900) -> bool:
    if lease_seconds <= 0 or not lease_token:
        raise ValueError("valid lease is required")
    _ensure()
    with _connect() as connection:
        row = connection.execute(
            "UPDATE ocr_jobs SET lease_expires_at=now() + (%s * interval '1 second'), updated_at=now() "
            "WHERE id=%s AND status='leased' AND lease_token=%s AND lease_expires_at>now() RETURNING id",
            (lease_seconds, job_id, lease_token),
        ).fetchone()
    return row is not None


def complete_job(
    job_id: int,
    lease_token: str,
    *,
    observation_set_hash: str,
    result_payload: dict[str, Any],
    cache_hit: bool = False,
    observation_count: int | None = None,
    cache_input_fingerprint: str | None = None,
    processing_ms: int | None = None,
) -> dict | None:
    """現在のlease token所有者だけが完了できる。cache_input_fingerprint＝この job が使った推論cacheのキー。
    processing_ms＝この仕事を読むのにかかった時間。取り置きを使った仕事（cache_hit）では書かない。
    """
    result_hash = _tagged_hash(observation_set_hash)
    fingerprint = _tagged_hash(cache_input_fingerprint) if cache_input_fingerprint else None
    if observation_count is None:
        observations = result_payload.get("observations")
        observation_count = len(observations) if isinstance(observations, list) else 0
    if observation_count < 0:
        raise ValueError("observation_count must not be negative")
    if processing_ms is not None and processing_ms < 0:
        raise ValueError("processing_ms must not be negative")
    elapsed = None if cache_hit else processing_ms
    _ensure()
    with _connect() as connection:
        return connection.execute(_bumped(
            "UPDATE ocr_jobs SET status='succeeded', result_observation_set_hash=%s, result_payload=%s, "
            "cache_hit=%s, observation_count=%s, cache_input_fingerprint=%s, processing_ms=%s, "
            "lease_owner=NULL, lease_token=NULL, lease_expires_at=NULL, error_code=NULL, error_detail=NULL, "
            "updated_at=now(), finished_at=now() "
            "WHERE id=%s AND status='leased' AND lease_token=%s AND lease_expires_at>now() RETURNING *"),
            (result_hash, Json(result_payload), cache_hit, observation_count, fingerprint, elapsed, job_id, lease_token),
        ).fetchone()


def fail_job(
    job_id: int,
    lease_token: str,
    *,
    error_code: str,
    error_detail: str | None = None,
    retryable: bool,
    retry_delay_seconds: int = 30,
) -> dict | None:
    """retryableかつ試行余地があればqueueへ戻し、それ以外はfailedで確定する。"""
    if not error_code.strip() or retry_delay_seconds < 0:
        raise ValueError("invalid OCR failure")
    _ensure()
    with _connect() as connection:
        return connection.execute(_bumped(
            "UPDATE ocr_jobs SET "
            "status=CASE WHEN %s AND attempts<max_attempts THEN 'queued' ELSE 'failed' END, "
            "available_at=CASE WHEN %s AND attempts<max_attempts "
            " THEN now() + (%s * interval '1 second') ELSE available_at END, "
            "lease_owner=NULL, lease_token=NULL, lease_expires_at=NULL, error_code=%s, error_detail=%s, "
            "updated_at=now(), finished_at=CASE WHEN %s AND attempts<max_attempts THEN NULL ELSE now() END "
            "WHERE id=%s AND status='leased' AND lease_token=%s AND lease_expires_at>now() RETURNING *"),
            (retryable, retryable, retry_delay_seconds, error_code.strip(), error_detail,
             retryable, job_id, lease_token),
        ).fetchone()


def _failed_filter(error_codes: Sequence[str] | None, world: str | None) -> tuple[str, list[Any]]:
    codes = None
    if error_codes is not None:
        codes = [str(code).strip() for code in error_codes]
        if not codes or any(not code for code in codes):
            raise ValueError("error_codes must be non-empty strings")
    where = "status='failed'"
    params: list[Any] = []
    if codes is not None:
        where += " AND error_code = ANY(%s)"
        params.append(codes)
    if world is not None:
        where += " AND world=%s"
        params.append(_world_id(world))
    return where, params


def count_failed_jobs(*, error_codes: Sequence[str] | None = None, world: str | None = None) -> dict[str, int]:
    """failed の job 数を error_code 別に返す（理由なしは空文字）。`requeue_failed_jobs` と同じ絞り込み。"""
    where, params = _failed_filter(error_codes, world)
    _ensure()
    with _connect() as connection:
        rows = connection.execute(
            f"SELECT COALESCE(error_code,'') AS error_code, count(*) AS count FROM ocr_jobs WHERE {where} "
            "GROUP BY 1 ORDER BY 1", params,
        ).fetchall()
    return {str(row["error_code"]): int(row["count"]) for row in rows}


def requeue_failed_jobs(*, error_codes: Sequence[str] | None = None, world: str | None = None) -> int:
    """failed の job を queued へ戻し attempts を 0 にして、積み直した件数を返す。

    `error_codes`（理由）・`world`（資料フォルダ）で絞れる。leased／queued／succeeded などは触らない。
    """
    where, params = _failed_filter(error_codes, world)
    _ensure()
    with _connect() as connection:
        row = connection.execute(_bumped(
            "UPDATE ocr_jobs SET status='queued', attempts=0, available_at=now(), "
            "lease_owner=NULL, lease_token=NULL, lease_expires_at=NULL, error_code=NULL, error_detail=NULL, "
            f"updated_at=now(), finished_at=NULL WHERE {where} RETURNING world, source_rel_path",
            "SELECT count(*) AS count FROM changed"), params,
        ).fetchone()
        return int(row["count"])


def cancel_unsupported_image_job(job_id: int, lease_token: str) -> dict | None:
    """読めない画像形式の job を、lease を確認した上で cancelled に終端する（失敗には数えない）。"""
    _ensure()
    with _connect() as connection:
        return connection.execute(_bumped(
            "UPDATE ocr_jobs SET status='cancelled', lease_owner=NULL, lease_token=NULL, lease_expires_at=NULL, "
            "error_code='unsupported_image_format', error_detail='image format is not readable', "
            "updated_at=now(), finished_at=now() "
            "WHERE id=%s AND status='leased' AND lease_token=%s AND lease_expires_at>now() RETURNING *"),
            (job_id, lease_token),
        ).fetchone()


def mark_stale(job_id: int, lease_token: str, *, reason: str = "source_document_changed") -> dict | None:
    """読んでいる途中で今のものでなくなった仕事を、lease を確かめて古い扱いで終える。"""
    _ensure()
    with _connect() as connection:
        return connection.execute(_bumped(
            "UPDATE ocr_jobs SET status='stale', lease_owner=NULL, lease_token=NULL, lease_expires_at=NULL, "
            "error_code='stale_document', error_detail=%s, updated_at=now(), finished_at=now() "
            "WHERE id=%s AND status='leased' AND lease_token=%s AND lease_expires_at>now() RETURNING *"),
            (reason, job_id, lease_token),
        ).fetchone()


def _retire_other_profile_work(connection, engine_profile_hash: str, world: str | None) -> dict[str, int]:
    # 守ること: ocr_refresh_runs → ocr_jobs の順に更新する（purge_world と同じ順）。
    world_clause = " AND world=%s" if world is not None else ""
    tail = [world] if world is not None else []
    idle = "(status='queued' OR (status='leased' AND lease_expires_at<=now()))"
    other = "(engine_profile_hash<%s OR engine_profile_hash>%s) AND status IN ('queued','leased')"
    runs = connection.execute(
        "UPDATE ocr_refresh_runs SET status='cancelled', lease_owner=NULL, lease_token=NULL, "
        "lease_expires_at=NULL, error_code='stale_profile', error_detail='engine profile is no longer current', "
        "updated_at=now(), finished_at=now() "
        f"WHERE {other} AND {idle}{world_clause}",
        [engine_profile_hash, engine_profile_hash, *tail],
    )
    jobs = connection.execute(_bumped(
        "UPDATE ocr_jobs SET status='stale', lease_owner=NULL, lease_token=NULL, lease_expires_at=NULL, "
        "error_code='stale_profile', error_detail='engine profile is no longer current', "
        "updated_at=now(), finished_at=now() "
        f"WHERE {other} AND {idle}{world_clause} RETURNING world, source_rel_path",
        "SELECT count(*) AS count FROM changed"),
        [engine_profile_hash, engine_profile_hash, *tail],
    ).fetchone()
    return {"jobs": int(jobs["count"]), "refresh_runs": int(runs.rowcount)}


def retire_other_profile_work(engine_profile_hash: str, *, world: str | None = None) -> dict[str, int]:
    """現行でない engine profile の未着手の仕事（queued・期限切れの leased）を終端する。

    job は stale、refresh run は cancelled にする。失敗には数えない。実行中（期限内の lease）には触らない。
    """
    profile = _tagged_hash(engine_profile_hash)
    selected_world = _world_id(world) if world is not None else None
    _ensure()
    with _connect() as connection:
        return _retire_other_profile_work(connection, profile, selected_world)


def prune_result_cache(world: str, *, used_before, expanding_run_id: int | None = None) -> int:
    """その資料フォルダの推論の結果の取り置きのうち、`used_before` より前に使われ、同じ資料フォルダ・同じ engine profile のどの仕事の行
    （`cache_input_fingerprint`）からも使われていないものを消す。消した数を返す。
    同じ資料フォルダ・同じ engine profile に、待ち・読んでいる途中（queued・leased）の仕事か、展開の終わっていない回
    （`expanding_run_id` の回を除く queued・leased）があれば、その profile の取り置きは消さない（どれを使うかが決まっていない）。
    """
    selected_world = _world_id(world)
    _ensure()
    with _connect() as connection:
        return connection.execute(
            "DELETE FROM ocr_result_cache AS cache WHERE cache.world=%s AND cache.last_used_at < %s "
            "AND NOT EXISTS (SELECT 1 FROM ocr_jobs AS job WHERE job.world=cache.world "
            "AND job.engine_profile_hash=cache.engine_profile_hash AND job.cache_input_fingerprint=cache.input_fingerprint) "
            "AND NOT EXISTS (SELECT 1 FROM ocr_jobs AS pending WHERE pending.world=cache.world "
            "AND pending.engine_profile_hash=cache.engine_profile_hash AND pending.status IN ('queued','leased')) "
            "AND NOT EXISTS (SELECT 1 FROM ocr_refresh_runs AS run WHERE run.world=cache.world "
            "AND run.engine_profile_hash=cache.engine_profile_hash AND run.status IN ('queued','leased') "
            "AND run.id IS DISTINCT FROM %s)",
            (selected_world, used_before, expanding_run_id),
        ).rowcount


def purge_world(world: str, *, row: ReplaceRow) -> dict[str, int]:
    """World削除/rebind用。OCR本文を含むjob/文書の状態/cache/runを1 transactionで消去する（消去の行を持つ呼び出しだけが呼べる）。"""
    selected_world = _world_id(world)
    _ensure()
    with _connect() as connection:
        check_held_in(connection, row, selected_world)
        runs = connection.execute(
            "DELETE FROM ocr_refresh_runs WHERE world=%s", (selected_world,),
        )
        jobs = connection.execute(
            "DELETE FROM ocr_jobs WHERE world=%s", (selected_world,),
        )
        # 守ること: 取り置きを書く行（仕事）を消してから取り置きを消す
        documents = connection.execute(
            "DELETE FROM ocr_documents WHERE world=%s", (selected_world,),
        )
        cache = connection.execute(
            "DELETE FROM ocr_result_cache WHERE world=%s", (selected_world,),
        )
        counts = {"jobs": int(jobs.rowcount), "documents": int(documents.rowcount),
                  "cache_entries": int(cache.rowcount), "refresh_runs": int(runs.rowcount)}
    return counts


def delete_outdated_terminal_jobs(world: str, source_rel_path: str, source_content_hash: str) -> int:
    """その文書の、今の中身のハッシュでない終端の行を消す（公開の後に呼ぶ。公開の材料に入らない行なので change_seq は進めない）。"""
    _ensure()
    with _connect() as connection:
        return int(connection.execute(
            "DELETE FROM ocr_jobs WHERE world=%s AND source_rel_path=%s AND source_content_hash<>%s "
            "AND status IN ('succeeded','failed','stale','cancelled')",
            (_world_id(world), _relative_path(source_rel_path), _tagged_hash(source_content_hash)),
        ).rowcount)


def forget_document(world: str, source_rel_path: str) -> None:
    """その文書の仕事の行（読んでいる途中の行も）と文書ごとの状態の行を、1 つのトランザクションで消す。
    守ること: `ocr_documents.document_lock` の中で、grep 用の平文を消した後に呼ぶ。
    """
    scope = (_world_id(world), _relative_path(source_rel_path))
    _ensure()
    with _connect() as connection:
        connection.execute("DELETE FROM ocr_jobs WHERE world=%s AND source_rel_path=%s", scope)
        connection.execute("DELETE FROM ocr_documents WHERE world=%s AND source_rel_path=%s", scope)


def record_worker_heartbeat(
    worker_id: str,
    *,
    engine_profile_hash: str,
    available: bool,
    unavailable_reason: str | None,
    model_hashes_valid: bool,
    status: str,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """隔離worker自身が依存/model availabilityを記録する。FastAPI側でPaddleをimportしない。"""
    if not worker_id.strip() or status not in {"starting", "idle", "processing", "unavailable", "stopping"}:
        raise ValueError("invalid OCR worker heartbeat")
    profile = _tagged_hash(engine_profile_hash)
    if available and (unavailable_reason is not None or not model_hashes_valid):
        raise ValueError("available worker must have valid models and no unavailable reason")
    _ensure()
    with _connect() as connection:
        return connection.execute(
            "INSERT INTO ocr_worker_heartbeats (worker_id, engine_profile_hash, available, unavailable_reason, "
            "model_hashes_valid, status, metadata) VALUES (%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (worker_id) DO UPDATE SET engine_profile_hash=EXCLUDED.engine_profile_hash, "
            "available=EXCLUDED.available, unavailable_reason=EXCLUDED.unavailable_reason, "
            "model_hashes_valid=EXCLUDED.model_hashes_valid, status=EXCLUDED.status, metadata=EXCLUDED.metadata, "
            "last_seen_at=now() RETURNING *",
            (worker_id.strip(), profile, available, unavailable_reason, model_hashes_valid, status, Json(metadata or {})),
        ).fetchone()


def live_worker_ids(engine_profile_hash: str, *, within_seconds: float) -> list[str]:
    """同じ engine profile で、生存の記録が `within_seconds` 秒以内に新しく、使える・止まる途中でないワーカーの worker_id（worker_id の順）。"""
    profile = _tagged_hash(engine_profile_hash)
    with _connect() as connection:
        rows = connection.execute(
            "SELECT worker_id FROM ocr_worker_heartbeats WHERE engine_profile_hash=%s AND available "
            "AND status <> 'stopping' AND last_seen_at >= now() - (%s * interval '1 second')",
            (profile, within_seconds),
        ).fetchall()
    return sorted(str(row["worker_id"]) for row in rows)


def worker_availability_summary(
    engine_profile_hash: str, *, stale_seconds: int = 900, timeout: float | None = None,
) -> dict[str, Any]:
    """API用。直近heartbeatが無ければworker不在としてavailable=falseを返す。"""
    if stale_seconds <= 0:
        raise ValueError("stale_seconds must be positive")
    profile = _tagged_hash(engine_profile_hash)
    # 読み取り専用（doctor／status からも呼ばれる）＝スキーマ初期化(DDL)は走らせない。表が無ければ不明で返す。
    try:
        with (_connect() if timeout is None else _connect_bounded(timeout, int(timeout * 1000))) as connection:
            rows = connection.execute(
                "SELECT worker_id, available, unavailable_reason, model_hashes_valid, status, metadata, last_seen_at "
                "FROM ocr_worker_heartbeats WHERE engine_profile_hash=%s AND status <> 'stopping' "
                "AND last_seen_at >= now() - (%s * interval '1 second') ORDER BY last_seen_at DESC",
                (profile, stale_seconds),
            ).fetchall()
    except psycopg.errors.UndefinedTable:
        return {"available": False, "unavailable_reason": "schema_not_ready", "model_hashes_valid": False,
                "engine_profile_hash": profile, "worker_count": 0, "last_seen_at": None, "workers": []}
    for row in rows:
        if row["available"] and (row.get("metadata") or {}).get("samples_only"):
            row.update(available=False, unavailable_reason="samples_only")
    usable = [row for row in rows if row["available"] and row["model_hashes_valid"]]
    latest = rows[0] if rows else None
    return {
        "available": bool(usable),
        "unavailable_reason": None if usable else (
            latest.get("unavailable_reason") or "worker_unavailable" if latest else "worker_not_seen"
        ),
        "model_hashes_valid": bool(usable),
        "engine_profile_hash": profile,
        "worker_count": len(rows),
        "last_seen_at": latest.get("last_seen_at") if latest else None,
        "workers": rows,
    }


def _result_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def get_cached_result(world: str, input_fingerprint: str, engine_profile_hash: str) -> dict | None:
    fingerprint, profile = _tagged_hash(input_fingerprint), _tagged_hash(engine_profile_hash)
    _ensure()
    with _connect() as connection:
        return connection.execute(
            "UPDATE ocr_result_cache SET last_used_at=now() WHERE world=%s AND input_fingerprint=%s "
            "AND engine_profile_hash=%s RETURNING *",
            (world, fingerprint, profile),
        ).fetchone()


def put_cached_result_for_lease(
    job_id: int,
    lease_token: str,
    world: str,
    input_fingerprint: str,
    engine_profile_hash: str,
    result_payload: dict[str, Any],
) -> dict | None:
    """有効なjob leaseを同じtransactionでlockできた場合だけ推論cacheをcommitする。"""
    if not lease_token:
        raise ValueError("valid lease token is required")
    selected_world = _world_id(world)
    fingerprint, profile = _tagged_hash(input_fingerprint), _tagged_hash(engine_profile_hash)
    result_hash = _result_hash(result_payload)
    _ensure()
    with _connect() as connection:
        owned = connection.execute(
            "SELECT id FROM ocr_jobs WHERE id=%s AND world=%s AND status='leased' AND lease_token=%s "
            "AND lease_expires_at>now() FOR UPDATE",
            (job_id, selected_world, lease_token),
        ).fetchone()
        if owned is None:
            return None
        connection.execute(
            "INSERT INTO ocr_result_cache (world, input_fingerprint, engine_profile_hash, result_hash, result_payload) "
            "VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (selected_world, fingerprint, profile, result_hash, Json(result_payload)),
        )
        return connection.execute(
            "UPDATE ocr_result_cache SET last_used_at=now() WHERE world=%s AND input_fingerprint=%s "
            "AND engine_profile_hash=%s RETURNING *",
            (selected_world, fingerprint, profile),
        ).fetchone()
