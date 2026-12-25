"""管理者が選んだ見本を隔離 OCR ワーカーで毎回読み、受け取った文字を確認する。"""
from __future__ import annotations

import logging
import time
import uuid

from . import ops_stop
from .check_steps import step
from .ingest import ocr_engine, ocr_memgate, ocr_switch
from .store import worker_diagnostic as relay
from .store import ocr_jobs

_WAIT = 90
_POLL = 0.5
_log = logging.getLogger("sherpa")


def _unknown(label, reason):
    return {"status": "incomplete", "reason": reason, "stages": [step(label, "incomplete", reason)]}


def _request(kind, profile):
    key = uuid.uuid4().hex
    if not relay.submit(key, kind, profile, _WAIT):
        return _unknown("見本の依頼", "別の見本を確認中です。終了後にもう一度お試しください。")
    deadline = time.monotonic() + _WAIT
    claimed = False
    try:
        while time.monotonic() < deadline:
            if ops_stop.stopping():
                return _unknown("結果の受信", "確認を中断しました。")
            row = relay.read(key)
            if not row:
                break
            claimed = row["claimed"]
            result = row["result"]
            if claimed and result:
                from .ingest.ocr_sample import EXPECTED

                expected = result.pop("sample_expected", None)
                if result["status"] == "ok" and expected != EXPECTED[kind]:
                    return _unknown("見本の確認", "日本語を含む見本の確認ができません。OCR ワーカーをアプリと同じ版に更新してください。")
                result["stages"].insert(0, step("ワーカーへの依頼", "ok", "今回の見本の処理結果を受け取りました。"))
                return result
            time.sleep(_POLL)
        if claimed:
            return _unknown("結果の受信", "ワーカーが依頼を受け取りましたが、期限内に結果を確認できませんでした。")
        return _unknown("ワーカーへの依頼", "期限内に受理されませんでした。ワーカーの版と稼働状況を確認してください。")
    finally:
        relay.clear(key)


def _check(kind, settings):
    if not ocr_switch.enabled(settings):
        return _unknown("OCR の設定", "OCR が無効のため、見本を読み取っていません。")
    profile = ocr_engine.profile_hash()
    try:
        info = ocr_jobs.worker_availability_summary(profile, stale_seconds=60, timeout=2)
    except Exception as exc:
        _log.warning("OCR 稼働確認不能: %s", type(exc).__name__)
        return _unknown("ワーカーの稼働", "稼働記録を取得できませんでした。")
    workers = [w for w in info["workers"] if w["status"] != "stopping"]
    if not workers:
        return _unknown("ワーカーの稼働", "直近1分の稼働を確認できません。OCR ワーカーの起動を確認してください。")
    if not any((w["available"] or w.get("unavailable_reason") == "samples_only")
               and w["model_hashes_valid"] for w in workers):
        reason = "OCR を利用できません。ワーカーのモデルと実行環境を確認してください。"
        return {"status": "ng", "reason": reason, "stages": [step("ワーカーの準備", "ng", reason)]}
    return _request(kind, profile)


def run(ids, settings):
    rows = []
    for kind in ids:
        started = time.monotonic()
        try:
            result = _check(kind, settings)
        except Exception as exc:
            _log.warning("OCR 見本の確認不能: %s", type(exc).__name__)
            result = _unknown("依頼の送受信", "確認用の依頼または結果を取得できませんでした。")
        rows.append({**result, "id": kind, "elapsed_ms": int((time.monotonic() - started) * 1000),
                     "note": "配布見本だけを処理します。登録資料の選択・予約・MCP の pdf_page_ocr は確認対象外です。"})
    return rows


def _process(job, engine, stopping, heartbeat, timeout):
    from .ingest.ocr_sample import run_sample

    def tick():
        if stopping.is_set() or not ocr_switch.enabled() or not relay.read(job["request_id"]):
            raise InterruptedError
        heartbeat("processing")

    seconds = min(timeout, float(job["remaining"]) - 3)
    if seconds <= 0:
        return _unknown("見本の処理", "確認期限が近いため、読み取っていません。")
    try:
        return run_sample(job["kind"], engine, tick, seconds)
    except InterruptedError:
        return _unknown("見本の処理", "停止または期限切れのため、読み取りを中断しました。")


def serve_pending(engine, gate, stopping, heartbeat, timeout):
    """常駐ワーカーだけが見本を取得する。通常の仕事取りとは独立して失敗を記録する。"""
    try:
        job = relay.claim(engine.engine_profile_hash)
        if not job:
            return False
        if gate.check(getattr(engine, "loaded", False)) != ocr_memgate.GO:
            result = _unknown("メモリの確認", "空きメモリ待ちのため見本を実行していません。")
        else:
            result = _process(job, engine, stopping, heartbeat, timeout)
        relay.finish(job["request_id"], result)
        heartbeat("idle")
        return True
    except Exception as exc:
        _log.warning("OCR 見本の処理不能: %s", type(exc).__name__)
        return False


def serve_samples_only(args, engine, gate, stopping, heartbeat, idle_unload):
    """登録後もマウントを切り替えるまでは原本の仕事を取らない。"""
    while not args.once and not stopping.is_set():
        if serve_pending(engine, gate, stopping, heartbeat, args.inference_timeout_seconds):
            idle_unload.worked()
            continue
        if gate.check(getattr(engine, "loaded", False)) == ocr_memgate.RELEASE:
            idle_unload.released(engine)
        idle_unload.idle(engine)
        heartbeat("idle")
        stopping.wait(args.poll_seconds)
    return 0
