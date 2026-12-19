"""資料フォルダごとの OCR の残り・済み・読めなかった件数と、かかる時間の見込み（取り込み画面の状態の欄）。
設計: docs/design/rag.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

import threading
import time
from typing import Any

from . import ocr_jobs
from .db import _connect

# 1 枚の平均を出すのに要る実績の枚数の下限と、平均に使う最近の実績の枚数の上限。
MIN_SAMPLES = 5
SAMPLE_LIMIT = 200
# 数えた結果（数え損ねたことも含む）を使い回す秒数と、1 回の問い合わせの上限。
CACHE_SECONDS = 30.0
STATEMENT_TIMEOUT_MS = 5000

# 仕事の種類の分け方。守ること: scripts/ocr/ocr_report.sh の種類の分け方と同じにする。
SCAN_PAGE = "(route_input->>'input_kind'='page_render' OR route_input->>'reason_code'='scan_page_image')"

_cache: dict[tuple[str, str], tuple[float, dict[str, Any] | None]] = {}
_key_locks: dict[tuple[str, str], threading.Lock] = {}
_cache_lock = threading.Lock()


class Uncounted(RuntimeError):
    """直前に数え損ね、`CACHE_SECONDS` の間は数え直さない。"""


def _measure(world: str, profile: str) -> dict[str, Any]:
    """DB から、残りの件数・済みと読めなかった件数・数えている途中か・使ったことがあるか・最近の実績を読む。"""
    # ① 今の設定の、まだ読める残りを種類ごとに数える ② 済みと読めなかった（失敗・試す回数を使い切った）を数える
    # ③ 展開の回が数えている途中か ④ 一度でも使ったか ⑤ 最近の実績の平均
    with _connect() as connection:
        connection.execute(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}")
        left = connection.execute(
            f"SELECT count(*) FILTER (WHERE {SCAN_PAGE}) AS scan_pages, count(*) AS total FROM ocr_jobs "
            "WHERE world=%s AND engine_profile_hash=%s AND status IN ('queued','leased') "
            f"AND {ocr_jobs._progressable_work()}",
            (world, profile),
        ).fetchone()
        finished = connection.execute(
            "SELECT count(*) FILTER (WHERE status='succeeded') AS done, "
            "count(*) FILTER (WHERE status<>'succeeded') AS failed FROM ocr_jobs "
            "WHERE world=%s AND engine_profile_hash=%s AND (status IN ('succeeded','failed') "
            f"OR (status IN ('queued','leased') AND NOT {ocr_jobs._progressable_work()}))",
            (world, profile),
        ).fetchone()
        counting = connection.execute(
            "SELECT 1 FROM ocr_refresh_runs AS run WHERE run.world=%s AND run.engine_profile_hash=%s "
            f"AND {ocr_jobs._progressable_work('run')} LIMIT 1", (world, profile),
        ).fetchone() is not None
        # 守ること: 索引（ocr_jobs_document）の並びで 1 行だけ取る。
        used = bool(left["total"]) or counting or connection.execute(
            "SELECT 1 FROM ocr_jobs WHERE world=%s ORDER BY world, source_rel_path, status LIMIT 1", (world,),
        ).fetchone() is not None or connection.execute(
            "SELECT 1 FROM ocr_refresh_runs WHERE world=%s LIMIT 1", (world,),
        ).fetchone() is not None
        recent = connection.execute(
            "SELECT count(*) AS samples, avg(processing_ms) AS avg_ms FROM (SELECT processing_ms FROM ocr_jobs "
            "WHERE engine_profile_hash=%s AND processing_ms IS NOT NULL AND status='succeeded' "
            "ORDER BY finished_at DESC LIMIT %s) AS recent",
            (profile, SAMPLE_LIMIT),
        ).fetchone()
    scan_pages = int(left["scan_pages"])
    return {
        "scan_pages": scan_pages, "embedded_images": int(left["total"]) - scan_pages,
        "done": int(finished["done"]), "failed": int(finished["failed"]),
        "counting": counting, "used": used,
        "samples": int(recent["samples"]),
        "avg_ms": float(recent["avg_ms"]) if recent["avg_ms"] is not None else None,
    }


def _workers(profile: str) -> int:
    """今の設定で動いている OCR のワーカーの本数（生存の記録が新しく、止まる途中でなく、使えるもの）。"""
    rows = ocr_jobs.worker_availability_summary(profile)["workers"]
    return sum(1 for row in rows
               if row["status"] != "stopping" and row["available"] and row["model_hashes_valid"])


def _cached(world: str, profile: str) -> dict[str, Any]:
    """`_measure` と `_workers` の結果を `CACHE_SECONDS` の間使い回す。数え損ねたこともその間は覚えて `Uncounted` を返す。
    守ること: 同じ資料フォルダの数え直しは同時に 1 本だけにする。
    """
    key = (world, profile)

    def fresh() -> tuple[float, dict[str, Any] | None] | None:
        hit = _cache.get(key)
        return hit if hit is not None and time.monotonic() - hit[0] < CACHE_SECONDS else None

    with _cache_lock:
        hit = fresh()
        lock = _key_locks.setdefault(key, threading.Lock())
    if hit is None:
        with lock:
            with _cache_lock:
                hit = fresh()
            if hit is None:
                try:
                    measured: dict[str, Any] | None = {**_measure(world, profile), "workers": _workers(profile)}
                except Exception:
                    with _cache_lock:
                        _cache[key] = (time.monotonic(), None)
                    raise
                hit = (time.monotonic(), measured)
                with _cache_lock:
                    _cache[key] = hit
    if hit[1] is None:
        raise Uncounted("直前に OCR の残りを数え損ねました")
    return hit[1]


def clear_cache() -> None:
    """使い回している結果を捨てる。"""
    with _cache_lock:
        _cache.clear()
        _key_locks.clear()


def summary(world: str, engine_profile_hash: str, *, enabled: bool) -> dict[str, Any]:
    """状態の欄の OCR の残り。数字と状態だけを返す（文言は画面が組む）。数え損ねたときは例外を伝える。

    `shown` は段を出すか（OCR が切で、一度も使っていない資料フォルダは出さない）。
    `done`・`failed` は今の設定の読み終えた件数と、読めなかった件数（失敗した・試す回数を使い切って読まれない）。
    `seconds_per_item` は実績が `MIN_SAMPLES` 枚に届かなければ None。`eta_seconds` は OCR が入・ワーカーが 1 本以上・
    1 枚の平均があり、残りが 1 件以上のときだけ、残りの件数 × 1 枚の平均秒 ÷ ワーカーの本数。
    """
    measured = _cached(ocr_jobs._world_id(world), ocr_jobs._tagged_hash(engine_profile_hash))
    remaining = measured["scan_pages"] + measured["embedded_images"]
    seconds = (measured["avg_ms"] / 1000.0
               if measured["samples"] >= MIN_SAMPLES and measured["avg_ms"] is not None else None)
    workers = measured["workers"]
    eta = remaining * seconds / workers if enabled and remaining > 0 and workers > 0 and seconds is not None else None
    return {
        "counted": True, "shown": enabled or measured["used"], "enabled": enabled,
        "scan_pages": measured["scan_pages"], "embedded_images": measured["embedded_images"],
        "done": measured["done"], "failed": measured["failed"],
        "counting": measured["counting"], "workers": workers,
        "samples": measured["samples"], "min_samples": MIN_SAMPLES,
        "seconds_per_item": seconds, "eta_seconds": eta,
    }
