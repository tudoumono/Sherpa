"""回答のときの急ぎの OCR: 選ばれた入力の仕事の行を急ぎにする・その結果を見る・期限内の急ぎがあるかを見る。
設計: docs/design/rag.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .db import _connect, _ensure
from .ocr_jobs import (
    LEASEABLE, RUSHING, _bumped, _insert_job, _relative_path, _tagged_hash, _upsert_document, _world_id,
    manifest_job_values,
)

MISSING = "missing"
_ROW_KEY = "world=%s AND source_rel_path=%s AND source_content_hash=%s AND engine_profile_hash=%s"


def _retryable_error_codes() -> list[str]:
    from ..ingest.ocr_errors import RETRYABLE_ERROR_CODES
    return sorted(RETRYABLE_ERROR_CODES)


def _targets(world: str, manifest: Any, route_input_ids: Sequence[str], engine_profile_hash: str):
    """対象の行の鍵と、選ばれた入力ごとの仕事の行の値（展開と同じ値・加点なし）。"""
    ids = sorted(set(route_input_ids))
    if not ids:
        raise ValueError("route_input_ids are required")
    prepared = {values[4]: (values, priority)
                for values, priority in manifest_job_values(world, manifest, engine_profile_hash)}
    unknown = [route_id for route_id in ids if route_id not in prepared]
    if unknown:
        raise ValueError("route inputs are not selected in the manifest")
    key = (_world_id(world), _relative_path(manifest.source_rel_path),
           _tagged_hash(manifest.source_content_hash), _tagged_hash(engine_profile_hash))
    return key, ids, prepared


def request_rush(
    world: str,
    manifest: Any,
    route_input_ids: Sequence[str],
    *,
    engine_profile_hash: str,
    rush_seconds: float,
    max_attempts: int = 3,
) -> list[dict[str, Any]]:
    """選ばれた入力の仕事の行を、DB の今から `rush_seconds` 秒の急ぎにし、入力ごとの今の状態を返す（`rush_results` と同じ形）。

    成功済みの行は書かない。待ち・lease 中の行は期限を延ばす（期限の中なら頼んだ時刻は据え置く）。やり直せる失敗の行は
    待ちへ戻して急ぎにする。行が無い入力は展開と同じ値で積んで急ぎにする。古い扱い・取り消し・やり直せない失敗は触らない。

    守ること: 秘匿名・除外・範囲・symlink は呼ぶ前に確かめる（ここでは見ない）。
    """
    # ① 対象の行を鍵の順に lock する ② 無い行を積む（積めたら文書の回数を進める）
    # ③ やり直せる失敗を待ちへ戻す（回数を進める）④ 待ち・lease 中を急ぎにする（回数は進めない）
    if not rush_seconds > 0:
        raise ValueError("rush_seconds must be positive")
    key, ids, prepared = _targets(world, manifest, route_input_ids, engine_profile_hash)
    rush_set = (
        "rush_at=CASE WHEN rush_until > now() THEN rush_at ELSE now() END, "
        "rush_until=GREATEST(COALESCE(rush_until, now()), now() + (%s * interval '1 second'))"
    )
    _ensure()
    with _connect() as connection:
        existing = {row["route_input_id"] for row in connection.execute(
            f"SELECT route_input_id FROM ocr_jobs WHERE {_ROW_KEY} AND route_input_id = ANY(%s) "
            "ORDER BY route_input_id FOR UPDATE", (*key, ids),
        ).fetchall()}
        inserted = False
        for route_id in ids:
            if route_id not in existing:
                values, priority = prepared[route_id]
                inserted |= bool(_insert_job(connection, values, priority, max_attempts)["_inserted"])
        if inserted:
            _upsert_document(connection, *key, changed=True)
        connection.execute(_bumped(
            "UPDATE ocr_jobs SET status='queued', attempts=0, available_at=now(), "
            "lease_owner=NULL, lease_token=NULL, lease_expires_at=NULL, error_code=NULL, error_detail=NULL, "
            f"finished_at=NULL, updated_at=now(), {rush_set} "
            f"WHERE {_ROW_KEY} AND route_input_id = ANY(%s) AND status='failed' AND error_code = ANY(%s) "
            "RETURNING world, source_rel_path", "SELECT 1"),
            (rush_seconds, *key, ids, _retryable_error_codes()),
        )
        connection.execute(
            f"UPDATE ocr_jobs SET {rush_set} "
            f"WHERE {_ROW_KEY} AND route_input_id = ANY(%s) AND status IN ('queued','leased')",
            (rush_seconds, *key, ids),
        )
        return _results(connection, key, ids)


def _lines(payload: Any) -> list[dict[str, Any]]:
    observations = payload.get("observations") if isinstance(payload, dict) else None
    return [
        {"text": item.get("text", ""), "confidence": item.get("confidence"),
         "use_for_answer": bool(item.get("use_for_answer"))}
        for item in observations or [] if isinstance(item, dict) and item.get("kind") == "ocr_text"
    ]


def _results(connection, key: tuple, ids: list[str]) -> list[dict[str, Any]]:
    rows = {row["route_input_id"]: row for row in connection.execute(
        "SELECT route_input_id, status, error_code, result_payload, rush_until > now() AS rushing "
        f"FROM ocr_jobs WHERE {_ROW_KEY} AND route_input_id = ANY(%s)", (*key, ids),
    ).fetchall()}
    out = []
    for route_id in ids:
        row = rows.get(route_id)
        if row is None:
            out.append({"route_input_id": route_id, "status": MISSING, "error_code": None, "lines": [], "rushing": False})
            continue
        out.append({
            "route_input_id": route_id, "status": row["status"], "error_code": row["error_code"],
            "lines": _lines(row["result_payload"]) if row["status"] == "succeeded" else [],
            "rushing": bool(row["rushing"]),
        })
    return out


def rush_results(
    world: str, manifest: Any, route_input_ids: Sequence[str], *, engine_profile_hash: str,
) -> list[dict[str, Any]]:
    """入力ごとの今の状態を、渡した入力の名前の順に返す。

    各要素は `route_input_id`・`status`（仕事の行の状態か、行が消えていれば `missing`）・`error_code`・
    `lines`（成功していれば読めた行 `text`/`confidence`/`use_for_answer`）・`rushing`（急ぎの期限の中か）。
    """
    key, ids, _prepared = _targets(world, manifest, route_input_ids, engine_profile_hash)
    _ensure()
    with _connect() as connection:
        return _results(connection, key, ids)


def rush_pending(*, engine_profile_hash: str | None = None) -> bool:
    """今すぐ取り出せる、急ぎの期限の中の行があるか。"""
    profile_clause = " AND engine_profile_hash=%s" if engine_profile_hash is not None else ""
    params = [_tagged_hash(engine_profile_hash)] if engine_profile_hash is not None else []
    _ensure()
    with _connect() as connection:
        row = connection.execute(
            f"SELECT EXISTS (SELECT 1 FROM ocr_jobs WHERE {RUSHING} AND {LEASEABLE}{profile_clause}) AS hit",
            params,
        ).fetchone()
    return bool(row["hit"])
