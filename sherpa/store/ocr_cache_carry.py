"""推論の結果の取り置き（`ocr_result_cache`）を、環境の入れ替えをまたいで持ち越すための読み出しと書き入れ。
設計: docs/design/data.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import datetime
from typing import Any

from psycopg.types.json import Json

from .db import _connect, _ensure
from .ocr_jobs import _result_hash, _tagged_hash, _world_id

FIELDS = ("world", "input_fingerprint", "engine_profile_hash", "result_hash", "result_payload", "created_at")
_FETCH_SIZE = 500
_CONNECT_TIMEOUT_SECONDS = 10


class CacheTableMissing(Exception):
    """DB に取り置きの表か、書き出しに要る列が無い。"""


def iter_rows(world: str | None = None) -> Iterator[dict[str, Any]]:
    """取り置きの行（`FIELDS`）を資料フォルダ・engine profile・入力の指紋の順に少しずつ返す。`world` でその資料フォルダだけに絞る。
    表か列が無ければ CacheTableMissing。
    守ること: DDL を流さない（`_ensure` を呼ばない）・読み取り専用のトランザクションで読む・読み切るか `close()` するまで DB 接続を 1 本使う。"""
    where, args = ("", []) if world is None else (" WHERE world=%s", [_world_id(world)])
    with _connect(connect_timeout=_CONNECT_TIMEOUT_SECONDS) as connection:
        connection.read_only = True
        present = {row["column_name"] for row in connection.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() "
            "AND table_name='ocr_result_cache'").fetchall()}
        if not set(FIELDS) <= present:
            raise CacheTableMissing("ocr_result_cache")
        with connection.cursor(name="sherpa_ocr_cache_carry") as cursor:
            cursor.itersize = _FETCH_SIZE
            cursor.execute(
                "SELECT " + ", ".join(FIELDS) + " FROM ocr_result_cache" + where
                + " ORDER BY world, engine_profile_hash, input_fingerprint", args,
            )
            for row in cursor:
                yield dict(row)


def check_row(row: Any) -> dict[str, Any]:
    """書き出しのファイルの 1 行を確かめて、入れられる形（`created_at` は datetime）で返す。合わなければ ValueError。"""
    if not isinstance(row, dict) or set(row) != set(FIELDS):
        raise ValueError("unexpected fields")
    payload = row["result_payload"]
    if not isinstance(payload, dict) or not all(isinstance(row[key], str) for key in FIELDS if key != "result_payload"):
        raise ValueError("unexpected value type")
    checked = {
        "world": _world_id(row["world"]),
        "input_fingerprint": _tagged_hash(row["input_fingerprint"]),
        "engine_profile_hash": _tagged_hash(row["engine_profile_hash"]),
        "result_hash": _tagged_hash(row["result_hash"]),
        "result_payload": payload,
        "created_at": datetime.fromisoformat(row["created_at"]),
    }
    if checked["created_at"].tzinfo is None or checked["result_hash"] != _result_hash(payload):
        raise ValueError("result hash or time does not match")
    return checked


def payload_matches_hash(row: dict[str, Any]) -> bool:
    """行の中身から計算したハッシュが、行の `result_hash` と同じなら True。"""
    return row["result_hash"] == _result_hash(row["result_payload"])


def insert_rows(rows: Iterable[dict[str, Any]]) -> tuple[int, int]:
    """`check_row` を通した行を 1 つのトランザクションで足し、(足した数, 既にあって足さなかった数) を返す。
    守ること: 既にある鍵の行は上書きしない。途中で例外が出たら 1 行も足さない。"""
    _ensure()
    added = existing = 0
    with _connect() as connection:
        for row in rows:
            cursor = connection.execute(
                "INSERT INTO ocr_result_cache (world, input_fingerprint, engine_profile_hash, result_hash, result_payload, "
                "created_at) VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (row["world"], row["input_fingerprint"], row["engine_profile_hash"], row["result_hash"],
                 Json(row["result_payload"]), row["created_at"]),
            )
            if cursor.rowcount:
                added += 1
            else:
                existing += 1
    return added, existing
