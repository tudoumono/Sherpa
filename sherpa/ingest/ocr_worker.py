"""隔離 PaddleOCR worker の実行契約。公開中の証跡と同じ中身のハッシュの DB job だけを処理し、終えた文書ごとに観測を公開する。

Paddle は lazy import し、固定 version・固定 model hash が offline cache に揃わない限り起動しない。
既存の MD 変換 arm からは呼ばない。
設計: docs/design/rag.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import socket
import time
from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import Any, Callable

from . import ai_observation, evidence_ir, ocr_engine, ocr_input, ocr_memgate, ocr_priority, ocr_publish, ocr_router, ocr_switch, ocr_tidy, text_kind
from .ocr_errors import (  # noqa: F401
    OCRBindingError, OCRInferenceProcessError, OCRInputEscapedError, OCRInputNotFoundError, OCRInputSymlinkError,
    OCRInputTooLargeError, OCRLeaseLostError, OCRResourceExhaustedError, OCRStoppingError, OCRUnavailableError,
    OCRUnsupportedImageError, OCRWorkerError, OUT_OF_MEMORY_ERROR_CODE, TIMEOUT_ERROR_CODE, UNEXPECTED_ERROR_CODE,
)
from .ocr_memgate import IdleUnload, _idle_unload_seconds
from .ocr_settings import DEFAULT_OCR_MODEL, OCR_MODEL_SETS  # noqa: F401
from ..canonical_json import canonical_json
from ..store import ocr_documents, ocr_jobs, ocr_refresh_runs, ocr_rush


_log = logging.getLogger("sherpa")


@dataclass(frozen=True)
class WorkerResult:
    status: str
    job_id: int | None = None
    observation_set_hash: str | None = None
    error_code: str | None = None
    cache_hit: bool = False


class _JobLeaseMonitor:
    def __init__(
        self,
        *,
        worker_id: str,
        job_id: int,
        lease_token: str,
        lease_seconds: int,
        interval_seconds: float,
        heartbeat: Callable[[str], None] | None,
        should_stop: Callable[[], bool],
        renew: Callable[..., bool] | None = None,
    ):
        if lease_seconds <= 0 or interval_seconds <= 0 or interval_seconds >= lease_seconds:
            raise ValueError("lease monitor interval must be shorter than the positive lease TTL")
        self.renew = renew or ocr_jobs.renew_lease
        self.worker_id = worker_id
        self.job_id = job_id
        self.lease_token = lease_token
        self.lease_seconds = lease_seconds
        self.interval_seconds = interval_seconds
        self.heartbeat = heartbeat
        self.should_stop = should_stop
        self._next_update = 0.0

    def tick(self, *, force: bool = False) -> None:
        if self.should_stop():
            raise OCRStoppingError("OCR worker is stopping")
        now = time.monotonic()
        if not force and now < self._next_update:
            return
        if not self.renew(self.job_id, self.lease_token, lease_seconds=self.lease_seconds):
            raise OCRLeaseLostError("OCR job lease was lost")
        if self.heartbeat is not None:
            self.heartbeat("processing")
        self._next_update = now + self.interval_seconds


def _predict_with_monitor(
    engine: ocr_engine.OCREngine,
    prepared: ocr_input.PreparedOCRInput,
    *,
    timeout_seconds: float,
    monitor: _JobLeaseMonitor,
) -> ocr_engine.OCRPrediction:
    monitored = getattr(engine, "predict_monitored", None)
    if callable(monitored):
        return monitored(
            prepared.image_bytes,
            media_type=prepared.media_type,
            timeout_seconds=timeout_seconds,
            on_tick=monitor.tick,
        )
    # Fake/custom engine は小さな同期 protocol のまま。本番の Paddle は常に `PaddleProcessSupervisor` を使う
    started = time.monotonic()
    prediction = engine.predict(prepared.image_bytes, media_type=prepared.media_type)
    if time.monotonic() - started > timeout_seconds:
        raise TimeoutError("OCR input exceeded worker timeout")
    return prediction


_Publisher = Callable[[dict[str, Any]], None] | None


def _publish_document_if_needed(world: str, rel: str, publish_document: _Publisher, engine_profile_hash: str) -> bool:
    """文書が公開を要するなら公開する。公開を呼んだら True。"""
    if publish_document is None:
        return False
    if not ocr_documents.needs_publication(world, rel, engine_profile_hash=engine_profile_hash):
        return False
    publish_document({"world": world, "source_rel_path": rel, "engine_profile_hash": engine_profile_hash})
    return True


def _published(result: WorkerResult, ended: dict[str, Any] | None, publish_document: _Publisher,
               engine_profile_hash: str) -> WorkerResult:
    """終端にした仕事の文書が公開を要するなら公開する。完了した仕事の公開の失敗だけ `publish_failed` で返し、ほかの失敗は握りつぶす。"""
    if ended is None:
        return result
    try:
        _publish_document_if_needed(str(ended["world"]), str(ended["source_rel_path"]), publish_document, engine_profile_hash)
    except Exception:
        # OCR 結果は DB へ完了済み。文書の公開は idle 時に再試行できる
        if result.status == "succeeded":
            return replace(result, status="publish_failed", error_code="artifact_publish_failed")
    return result


_Ended = tuple[WorkerResult, dict[str, Any] | None]


def _stale_job(job_id: int, lease_token: str, *, status: str = "stale", reason: str | None = None,
               cache_hit: bool = False) -> _Ended:
    """仕事を古い扱いで終え、結果と終端にした行を返す。"""
    stale = ocr_jobs.mark_stale(job_id, lease_token, **({} if reason is None else {"reason": reason}))
    return WorkerResult(status=status, job_id=job_id, cache_hit=cache_hit), stale


def _fail_job(job_id: int, lease_token: str, *, error_code: str, error_detail: str, retryable: bool) -> _Ended:
    """仕事を失敗として書き、結果と、失敗で終端になった行を返す。"""
    failed = ocr_jobs.fail_job(job_id, lease_token, error_code=error_code, error_detail=error_detail, retryable=retryable)
    ended = failed if failed is not None and failed.get("status") == "failed" else None
    return WorkerResult(status="failed", job_id=job_id, error_code=error_code), ended


def _job_prediction(job: dict[str, Any], prepared: ocr_input.PreparedOCRInput, *, engine: ocr_engine.OCREngine, monitor: _JobLeaseMonitor,
                    inference_timeout_seconds: float) -> tuple[ocr_engine.OCRPrediction, bool]:
    """推論の結果と、キャッシュを使ったかを返す。キャッシュに無ければ推論し、lease を確かめてからキャッシュへ書く。"""
    cached = ocr_jobs.get_cached_result(job["world"], prepared.asset_sha256, engine.engine_profile_hash)
    if cached is not None:
        return ocr_engine.OCRPrediction.from_payload(cached["result_payload"]), True
    prediction = _predict_with_monitor(engine, prepared, timeout_seconds=inference_timeout_seconds, monitor=monitor)
    # lease を失った worker は共有 cache にも推論結果を commit しない
    monitor.tick(force=True)
    cached = ocr_jobs.put_cached_result_for_lease(
        int(job["id"]), str(job["lease_token"]), job["world"], prepared.asset_sha256, engine.engine_profile_hash,
        prediction.to_payload(),
    )
    if cached is None:
        raise OCRLeaseLostError("OCR job lease was lost before cache commit")
    return ocr_engine.OCRPrediction.from_payload(cached["result_payload"]), False


def _process_job(
    job: dict[str, Any], monitor: _JobLeaseMonitor, *, engine: ocr_engine.OCREngine, job_is_current: Callable[[dict[str, Any]], bool],
    load_ir: Callable[[dict[str, Any]], evidence_ir.EvidenceIR], resolve_source: Callable[[dict[str, Any]], Path],
    resolve_asset_root: Callable[[dict[str, Any]], Path], inference_timeout_seconds: float,
) -> _Ended:
    """取った仕事を 1 件処理し、結果と終端にした行を返す。失敗は例外のまま呼び出し元の後始末へ返す。"""
    # ① 文書の中身・profile・振り分け・秘匿名を確かめる ② 入力を用意する ③ 推論の結果を得る ④ 観測を作り完了を書く
    job_id, lease_token = int(job["id"]), str(job["lease_token"])
    started = time.monotonic()
    monitor.tick(force=True)
    if not job_is_current(job):
        return _stale_job(job_id, lease_token)
    if job["engine_profile_hash"] != engine.engine_profile_hash:
        raise OCRUnavailableError("worker profile does not match queued job")
    decision = ocr_router.OCRRouteDecision(**job["route_input"])
    if decision.status != "selected":
        raise OCRBindingError("leased route is not selected")
    # 更新前に投入された秘匿名ジョブは、本文を読む前に対象外にする（再試行せず失敗件数にも数えない）
    if text_kind.is_sensitive_doc_id(job["source_rel_path"]):
        _log.warning(
            "ocr_worker: 秘匿名のためOCRジョブを対象外にしました（ext=%s）",
            Path(job["source_rel_path"]).suffix.lower(),
        )
        return _stale_job(job_id, lease_token, status="excluded_sensitive", reason="sensitive_source_excluded")
    ir = load_ir(job)
    prepared = ocr_input.prepare_input(
        job, decision, source_path=resolve_source(job), asset_root=resolve_asset_root(job),
        on_progress=monitor.tick,
    )
    monitor.tick(force=True)
    prediction, cache_hit = _job_prediction(
        job, prepared, engine=engine, monitor=monitor, inference_timeout_seconds=inference_timeout_seconds,
    )
    observation_set = ocr_input.build_observation_set(
        ir=ir, decision=decision, prepared=prepared, prediction=prediction, engine=engine,
    )
    if not job_is_current(job):
        return _stale_job(job_id, lease_token, reason="source_document_changed_after_inference", cache_hit=cache_hit)
    monitor.tick(force=True)
    completed = ocr_jobs.complete_job(
        job_id, lease_token, observation_set_hash=observation_set.observation_set_hash,
        result_payload=json.loads(ai_observation.to_json_str(observation_set)),
        cache_hit=cache_hit, observation_count=len(observation_set.observations),
        cache_input_fingerprint=prepared.asset_sha256,
        processing_ms=None if cache_hit else max(0, round((time.monotonic() - started) * 1000)),
    )
    if completed is None:
        return WorkerResult(status="lease_lost", job_id=job_id, cache_hit=cache_hit), None
    return WorkerResult(
        status="succeeded", job_id=job_id, observation_set_hash=observation_set.observation_set_hash,
        cache_hit=cache_hit,
    ), completed


def run_once(
    worker_id: str,
    *,
    engine: ocr_engine.OCREngine,
    job_is_current: Callable[[dict[str, Any]], bool],
    load_ir: Callable[[dict[str, Any]], evidence_ir.EvidenceIR],
    resolve_source: Callable[[dict[str, Any]], Path],
    resolve_asset_root: Callable[[dict[str, Any]], Path],
    publish_document: _Publisher = None,
    lease_seconds: int = 90,
    lease_renew_interval_seconds: float = 15.0,
    inference_timeout_seconds: float = ocr_engine.PADDLE_CPU_PROFILE.max_input_seconds,
    heartbeat: Callable[[str], None] | None = None,
    should_stop: Callable[[], bool] = ocr_engine._never_stop,
) -> WorkerResult:
    """queue を1件処理する。取り込みの派生・検索への反映の状態は変えない。"""
    # ① 引数を確かめる ② 仕事を取る ③ lease の見張りを作る ④ 仕事を処理する ⑤ 失敗の種類ごとに後始末する
    # ⑥ 終端にした行があれば、その文書の公開を 1 回試みる
    if inference_timeout_seconds <= 0 or lease_seconds <= 0:
        raise ValueError("inference timeout and lease TTL must be positive")
    if lease_renew_interval_seconds <= 0 or lease_renew_interval_seconds >= lease_seconds:
        raise ValueError("lease monitor interval must be shorter than the lease TTL")
    job = ocr_switch.lease_next(
        worker_id, lease_seconds=lease_seconds, engine_profile_hash=engine.engine_profile_hash,
    )
    if job is None:
        return WorkerResult(status="idle")
    job_id, lease_token = int(job["id"]), str(job["lease_token"])
    monitor = _JobLeaseMonitor(
        worker_id=worker_id,
        job_id=job_id,
        lease_token=lease_token,
        lease_seconds=lease_seconds,
        interval_seconds=lease_renew_interval_seconds,
        heartbeat=heartbeat,
        should_stop=should_stop,
    )
    try:
        result, ended = _process_job(
            job, monitor, engine=engine, job_is_current=job_is_current, load_ir=load_ir,
            resolve_source=resolve_source, resolve_asset_root=resolve_asset_root,
            inference_timeout_seconds=inference_timeout_seconds,
        )
    except OCRLeaseLostError:
        return WorkerResult(status="lease_lost", job_id=job_id)
    except OCRStoppingError as exc:
        ocr_jobs.fail_job(
            job_id, lease_token, error_code=exc.error_code, error_detail=str(exc), retryable=True,
            retry_delay_seconds=0,
        )
        return WorkerResult(status="stopping", job_id=job_id, error_code=exc.error_code)
    except OCRUnsupportedImageError as exc:
        ended = ocr_jobs.cancel_unsupported_image_job(job_id, lease_token)
        result = WorkerResult(status="cancelled", job_id=job_id, error_code=exc.error_code)
    except OCRWorkerError as exc:
        result, ended = _fail_job(job_id, lease_token, error_code=exc.error_code, error_detail=str(exc),
                                  retryable=exc.retryable)
    except TimeoutError as exc:
        result, ended = _fail_job(job_id, lease_token, error_code=TIMEOUT_ERROR_CODE, error_detail=str(exc),
                                  retryable=True)
    except MemoryError as exc:
        result, ended = _fail_job(job_id, lease_token, error_code=OUT_OF_MEMORY_ERROR_CODE, error_detail=str(exc),
                                  retryable=False)
    except Exception as exc:
        result, ended = _fail_job(job_id, lease_token, error_code=UNEXPECTED_ERROR_CODE,
                                  error_detail=exc.__class__.__name__, retryable=True)
    return _published(result, ended, publish_document, engine.engine_profile_hash)


@dataclass(frozen=True)
class RefreshWorkerResult:
    status: str
    run_id: int | None = None
    manifests_processed: int = 0
    jobs_enqueued: int = 0
    error_code: str | None = None


def _walk_key(relative: str, *, directory: bool = False) -> tuple:
    """`_route_manifest_paths` の歩く順（その階層のファイルが先・下のフォルダが後・それぞれ名前の順）に単調な鍵。"""
    parts = relative.split("/")
    return tuple((1, name) for name in parts[:-1]) + ((1 if directory else 0, parts[-1]),)


def _route_manifest_paths(
    generation_root: Path,
    *,
    after: str | None,
    on_directory: Callable[[], None],
):
    """全 path を memory へ載せず、決定順で route manifest を stream する。`after`（cursor）があれば、歩く順でそれより後だけを出す。

    守ること: cursor との比べは歩く順の鍵（`_walk_key`）で行う（文字列の大小では比べない）。
    """
    candidate_root = Path(generation_root)
    if candidate_root.is_symlink():
        raise OCRBindingError("Canonical generation root is invalid")
    root = candidate_root.resolve(strict=True)
    if not root.is_dir():
        raise OCRBindingError("Canonical generation root is invalid")
    cursor = _walk_key(after) if after is not None else None
    for directory, directory_names, file_names in os.walk(root, topdown=True, followlinks=False):
        on_directory()
        current = Path(directory)
        base = current.relative_to(root).as_posix()
        prefix = "" if base == "." else base + "/"
        # cursor より前に歩き終えるフォルダは、中へ入らずに飛ばす
        directory_names[:] = sorted(
            name for name in directory_names if not (current / name).is_symlink()
            and (cursor is None or _walk_key(prefix + name, directory=True) >= cursor[:prefix.count("/") + 1])
        )
        for name in sorted(file_names):
            if not name.endswith(".ocr_route.json"):
                continue
            path = current / name
            if path.is_symlink() or not path.is_file():
                raise OCRBindingError("OCR route manifest must be a regular non-symlink file")
            relative = path.relative_to(root).as_posix()
            if cursor is not None and _walk_key(relative) <= cursor:
                continue
            yield relative, path


def _enqueue_route_manifest(
    run: dict[str, Any], root: Path, relative: str, route_path: Path, priority_context: Any, *,
    engine_profile_hash: str, lease_seconds: int, publish_document: _Publisher = None,
) -> int | None:
    """route manifest 1 つの仕事を積み、進みを書き、原本の中身が変わった文書の古い平文を消し、その文書が公開を要するなら公開する。
    積んだ数を返す（秘匿名で除外したら None）。"""
    run_id, lease_token = int(run["id"]), str(run["lease_token"])
    world = str(run["world"])
    source_rel_path = relative[: -len(".ocr_route.json")]
    if text_kind.is_sensitive_doc_id(source_rel_path):
        # 更新前に投入された秘匿名の Evidence は、本文を読まずに除外する（再投入せず、次回も同じ判定で除外する）
        _log.warning(
            "ocr_worker: 秘匿名のためEvidenceを対象外にしました（ext=%s）",
            Path(source_rel_path).suffix.lower(),
        )
        return None
    evidence_path = root.joinpath(*Path(source_rel_path + ".evidence.json").parts)
    if evidence_path.is_symlink() or not evidence_path.is_file():
        raise OCRBindingError(f"Evidence missing for route manifest: {source_rel_path}")
    ir = evidence_ir.read_json_file(evidence_path)
    manifest = ocr_router.from_json_str(route_path.read_text(encoding="utf-8"), ir=ir)
    counts = Counter(decision.status for decision in manifest.decisions)
    if not ocr_switch.enabled():
        raise OCRStoppingError("OCR was switched off during refresh")
    rows = ocr_jobs.enqueue_manifest_jobs(
        world,
        manifest,
        engine_profile_hash=engine_profile_hash,
        refresh_run=(run_id, lease_token),
        priority_bonus=ocr_priority.bonus(priority_context, source_rel_path),
    )
    if rows is None:
        raise OCRLeaseLostError("OCR refresh run was removed or lost before enqueue")
    if not ocr_refresh_runs.update_refresh_run_progress(
        run_id,
        lease_token,
        cursor_rel_path=relative,
        selected_delta=counts["selected"],
        excluded_delta=counts["excluded"],
        failed_binding_delta=counts["failed_binding"],
        jobs_delta=len(rows),
        lease_seconds=lease_seconds,
    ):
        raise OCRLeaseLostError("OCR refresh lease was lost while committing cursor")
    with contextlib.suppress(Exception):
        if publish_document is not None:
            from .. import worlds
            ocr_publish.drop_stale_text(world, source_rel_path, manifest.source_content_hash,
                                        observation_root=worlds.observation_dir(world))
    with contextlib.suppress(Exception):
        _publish_document_if_needed(world, source_rel_path, publish_document, engine_profile_hash)
    return len(rows)


def run_refresh_once(
    worker_id: str,
    *,
    engine_profile_hash: str,
    canonical_is_current: Callable[[str, str], bool],
    resolve_generation_root: Callable[[str, str], Path],
    publish_document: _Publisher = None,
    lease_seconds: int = 90,
    lease_renew_interval_seconds: float = 15.0,
    heartbeat: Callable[[str], None] | None = None,
    should_stop: Callable[[], bool] = ocr_engine._never_stop,
    tidy: bool = False,
    yield_to_rush: Callable[[], bool] | None = None,
) -> RefreshWorkerResult:
    """1 refresh run を stream 展開する。HTTP request はこの走査を実行しない。
    `tidy` が真なら、展開の終わりに、原本から消えた文書の OCR の記録を片付け、使われていない推論の結果の取り置きを消す。
    `yield_to_rush` が文書 1 つを積むごとに真を返したら、run を続きから再開できる形で待ちへ戻し `yielded` で返す。
    """
    # ① 引数を確かめる ② run を取る ③ lease の見張りを作る ④ route manifest を順に積む（急ぎがあれば譲る）⑤ 片付ける
    # ⑥ 失敗の種類ごとに後始末する
    if lease_seconds <= 0 or lease_renew_interval_seconds <= 0 or lease_renew_interval_seconds >= lease_seconds:
        raise ValueError("refresh lease interval must be shorter than the positive lease TTL")
    run = ocr_switch.lease_refresh_run(
        worker_id, lease_seconds=lease_seconds, engine_profile_hash=engine_profile_hash,
    )
    if run is None:
        return RefreshWorkerResult(status="idle")
    run_id, lease_token = int(run["id"]), str(run["lease_token"])
    started_at = datetime.now(timezone.utc)
    next_update = 0.0

    def tick(*, force: bool = False) -> None:
        nonlocal next_update
        if should_stop():
            raise OCRStoppingError("OCR worker is stopping")
        now = time.monotonic()
        if not force and now < next_update:
            return
        if not ocr_refresh_runs.renew_refresh_run(run_id, lease_token, lease_seconds=lease_seconds):
            raise OCRLeaseLostError("OCR refresh lease was lost")
        if heartbeat is not None:
            heartbeat("processing")
        next_update = now + lease_renew_interval_seconds

    processed = jobs_enqueued = 0

    def done(status: str, error_code: str | None = None) -> RefreshWorkerResult:
        return RefreshWorkerResult(status=status, run_id=run_id, manifests_processed=processed,
                                   jobs_enqueued=jobs_enqueued, error_code=error_code)

    try:
        tick(force=True)
        world = str(run["world"])
        generation = str(run["canonical_generation_id"])
        if run["engine_profile_hash"] != engine_profile_hash:
            raise OCRUnavailableError("refresh run profile does not match worker")
        if not canonical_is_current(world, generation):
            ocr_refresh_runs.mark_refresh_run_stale(run_id, lease_token)
            return done("stale")
        root = resolve_generation_root(world, generation)
        priority_context = ocr_priority.context_for(world)
        for relative, route_path in _route_manifest_paths(root, after=run.get("cursor_rel_path"), on_directory=tick):
            tick()
            enqueued = _enqueue_route_manifest(run, root, relative, route_path, priority_context,
                                               engine_profile_hash=engine_profile_hash, lease_seconds=lease_seconds,
                                               publish_document=publish_document)
            if enqueued is not None:
                processed += 1
                jobs_enqueued += enqueued
                next_update = time.monotonic() + lease_renew_interval_seconds
            if yield_to_rush is not None and yield_to_rush():
                ocr_refresh_runs.pause_refresh_run(run_id, lease_token, error_code="yield_to_rush",
                                                   error_detail="rush OCR work is waiting")
                return done("yielded")
        tick(force=True)
        if not canonical_is_current(world, generation):
            ocr_refresh_runs.mark_refresh_run_stale(run_id, lease_token)
            return done("stale")
        if tidy:
            ocr_tidy.after_expansion(world, root, is_current=lambda: canonical_is_current(world, generation),
                                     tick=tick, started_at=started_at, run_id=run_id)
        return done("lease_lost" if ocr_refresh_runs.complete_refresh_run(run_id, lease_token) is None else "refresh_completed")
    except OCRLeaseLostError:
        return done("lease_lost")
    except OCRStoppingError as exc:
        ocr_refresh_runs.pause_refresh_run(run_id, lease_token, error_code=exc.error_code, error_detail=str(exc))
        return done("stopping", exc.error_code)
    except OCRWorkerError as exc:
        ocr_refresh_runs.fail_refresh_run(
            run_id, lease_token, error_code=exc.error_code, error_detail=str(exc), retryable=exc.retryable,
        )
        return done("failed", exc.error_code)
    except Exception as exc:
        ocr_refresh_runs.fail_refresh_run(
            run_id, lease_token, error_code="refresh_failed", error_detail=exc.__class__.__name__, retryable=True,
        )
        return done("failed", "refresh_failed")


def _safe_world_file(root: Path, relative: str) -> Path:
    resolved_root = root.resolve()
    relative_path = Path(relative)
    if relative_path.is_absolute() or any(part in {"", ".", ".."} for part in relative_path.parts):
        raise OCRBindingError("world source path must be relative")
    candidate = resolved_root.joinpath(*relative_path.parts)
    resolved = ocr_input._resolve_inside_root(resolved_root, candidate, "world source")
    if not resolved.is_file():
        raise OCRBindingError("world source path is not a regular non-symlink file")
    return resolved


def _runtime_callbacks():
    """製品 worker CLI 用の、資料フォルダと公開中の派生の場所を解決する関数の組。絶対 path を job payload へ保存しない。"""
    from . import derived_generation
    from .. import worlds

    # Direct CLI 起動でも start.sh の mount 検査に依存しない。次のいずれかのときは起動を拒否する（DB 障害を空 registry に縮退しない）:
    # writable observation root が Canonical または全登録 World source と重なる／明示した read-only source root が全登録 World を包含しない
    worlds.observation_dir("ocr-worker-validation", validate_registered=True)
    allowed_ocr_root = worlds.validate_ocr_registered_sources()

    def generation_is_current(world: str, generation_id: str) -> bool:
        return derived_generation.active_generation_id(worlds.derived_dir(world)) == generation_id

    def generation_root(world: str, generation_id: str) -> Path:
        # `.ocr_route.json`/`.evidence.json` はいずれも ir 層に置く
        derived_root = worlds.derived_dir(world)
        if derived_generation.active_generation_id(derived_root) != generation_id:
            raise OCRBindingError("Canonical generation is no longer active")
        return derived_generation.active_ir_dir(derived_root)

    def load_ir(job: dict[str, Any]) -> evidence_ir.EvidenceIR:
        root = derived_generation.active_ir_dir(worlds.derived_dir(job["world"]))
        return ocr_input.read_evidence_cached(root.joinpath(*Path(job["source_rel_path"] + ".evidence.json").parts))

    def tree_settled(job: dict[str, Any]) -> bool:
        # 公開中の派生の木がそろい（世代の印・ir 層がある）、層の差し替え（退避の `.retired`）も 1 文書の差し替え（控え）も途中でなく、証跡がまだ無い
        from . import derived_swap
        from .derived import publish as derived_publish
        derived_root = worlds.derived_dir(job["world"])
        ir_dir = derived_generation.active_ir_dir(derived_root)
        evidence = ir_dir.joinpath(*Path(job["source_rel_path"] + ".evidence.json").parts)
        return (derived_generation.active_generation_id(derived_root) is not None and ir_dir.is_dir()
                and not ir_dir.with_name(ir_dir.name + derived_swap._RETIRED_SUFFIX).exists()
                and not evidence.with_name(evidence.name + derived_publish._RECONVERT_BACKUP_SUFFIX).exists()
                and not evidence.exists())

    def job_is_current(job: dict[str, Any]) -> bool:
        # 公開中の証跡が壊れている・公開中の木がそろっているのに証跡が無い（文書が消えた）ときは古い扱い。
        # それ以外で読めない（OSError）ときは再試行できる失敗（`OCRWorkerError`）
        try:
            return load_ir(job).source.content_hash == job["source_content_hash"]
        except FileNotFoundError as exc:
            if tree_settled(job):
                return False
            raise OCRWorkerError("公開中の証跡を読めません") from exc
        except OSError as exc:
            raise OCRWorkerError("公開中の証跡を読めません") from exc
        except ValueError:
            return False

    def resolve_source(job: dict[str, Any]) -> Path:
        root = worlds.world_dir(job["world"])
        if root is None:
            raise OCRBindingError("World source is unavailable")
        # 起動後の register/rebind や DB job 改変に備え、job の実読込の直前に再検証する
        try:
            worlds.validate_ocr_source_root(root, allowed_root=allowed_ocr_root)
        except ValueError as exc:
            raise OCRBindingError("World source is outside the configured OCR root") from exc
        return _safe_world_file(Path(root), job["source_rel_path"])

    def resolve_assets(job: dict[str, Any]) -> Path:
        rag_root = derived_generation.active_rag_dir(worlds.derived_dir(job["world"]))
        return rag_root.joinpath(*Path(job["source_rel_path"] + ".assets").parts)

    def publish(document: dict[str, Any]) -> None:
        # ocr_worker は ES・グラフ・rag.md・human_md マーカーにも更新の予約にも触れない（grep 用の平文と公開の記録だけ）
        ocr_publish.publish_document(
            document, observation_root=Path(worlds.observation_dir(document["world"])), load_ir=load_ir,
        )

    return generation_is_current, job_is_current, load_ir, resolve_source, resolve_assets, generation_root, publish


def _heartbeat_metadata(availability: ocr_engine.OCRAvailability, *, idle_unloaded: bool, gate: ocr_memgate.MemGate) -> dict[str, Any]:
    """生存の記録（heartbeat）の metadata。空きメモリ待ちとそのときの空きを含む。"""
    return {
        "paddleocr_version": availability.paddleocr_version,
        "paddlepaddle_version": availability.paddlepaddle_version,
        "pypdfium2_version": availability.pypdfium2_version,
        "pillow_version": availability.pillow_version,
        "model_hashes": availability.model_hashes,
        "cache_home": availability.cache_home,
        "idle_unloaded": idle_unloaded,
        **gate.fields(),
    }


def _parse_worker_args(argv: list[str] | None):
    """worker の引数を読み、範囲を確かめる（外れたら argparse の誤りで終わる）。"""
    import argparse

    parser = argparse.ArgumentParser(description="Slouch offline PaddleOCR observation worker")
    parser.add_argument("--once", action="store_true", help="1件またはidleを処理して終了")
    parser.add_argument("--poll-seconds", type=float, default=2.0)
    parser.add_argument("--worker-id", default=f"{socket.gethostname()}:{os.getpid()}")
    parser.add_argument("--paddle-cache", type=Path)
    parser.add_argument("--lease-seconds", type=int, default=90)
    parser.add_argument("--heartbeat-seconds", type=float, default=15.0)
    parser.add_argument("--inference-timeout-seconds", type=float, default=ocr_engine.PADDLE_CPU_PROFILE.max_input_seconds)
    args = parser.parse_args(argv)
    if args.poll_seconds <= 0:
        parser.error("--poll-seconds must be positive")
    if args.lease_seconds <= 0 or not 0 < args.heartbeat_seconds < args.lease_seconds:
        parser.error("--heartbeat-seconds must be positive and shorter than --lease-seconds")
    if not 0 < args.inference_timeout_seconds <= ocr_engine.PADDLE_CPU_PROFILE.max_input_seconds:
        parser.error("--inference-timeout-seconds exceeds the fixed profile limit")
    return args


def _live_worker_ids(engine_profile_hash: str, within_seconds: float) -> list[str] | None:
    """順位を決める生きているワーカーの一覧。DB を読めないときは None。"""
    try:
        return ocr_jobs.live_worker_ids(engine_profile_hash, within_seconds=within_seconds)
    except Exception:
        _log.warning("ocr_worker: 生きているワーカーを読めないため、前の順位のまま空きを見ます", exc_info=True)
        return None


def _heartbeat_recorder(worker_id: str, availability: ocr_engine.OCRAvailability, idle_unload: IdleUnload,
                        gate: ocr_memgate.MemGate, interval_seconds: float) -> Callable[[str], None]:
    """worker の生存の記録を書き、空きを見るときは順位を読み直す関数を返す。"""
    # ① 生存の記録を書く ② 空きを見るときだけ、記録の間隔の 3 倍以内に生きているワーカーから順位を決め直す
    def heartbeat(status: str) -> None:
        ocr_jobs.record_worker_heartbeat(
            worker_id,
            engine_profile_hash=availability.engine_profile_hash,
            available=availability.available,
            unavailable_reason=availability.unavailable_reason,
            model_hashes_valid=availability.model_hashes_valid,
            status=status,
            metadata=_heartbeat_metadata(availability, idle_unloaded=status == "idle" and idle_unload.unloaded, gate=gate),
        )
        if gate.min_free_mb > 0:
            gate.set_rank(worker_id, _live_worker_ids(availability.engine_profile_hash, 3 * interval_seconds))
    return heartbeat


def _publish_unpublished(publisher: Callable[[dict[str, Any]], None], engine_profile_hash: str,
                         rush_waiting: Callable[[], bool] | None) -> None:
    """公開が要る文書を公開する。`rush_waiting` があれば 1 件ごとに急ぎを見て、あれば残りを次の手すきへ回す。"""
    for candidate in ocr_documents.list_unpublished_documents(engine_profile_hash=engine_profile_hash):
        try:
            publisher(candidate)
        except Exception:
            _log.warning("ocr_worker: 文書の観測の公開に失敗しました（次の手すきで再試行）", exc_info=True)
        if rush_waiting is not None and rush_waiting():
            return


def _worker_loop(args: Any, engine: Any, callbacks: tuple, heartbeat: Callable[[str], None], stopping: Event,
                 idle_unload: IdleUnload, gate: ocr_memgate.MemGate) -> int:
    """止める合図が来るまで、空きメモリの確かめ・仕事・refresh・公開が要る文書の公開・待ちを回す。`--once` は 1 件で返す。"""
    generation_is_current, job_is_current, load_ir, resolve_source, resolve_assets, generation_root, publisher = callbacks
    last_printed: str | None = None

    def rush_waiting() -> bool:
        return ocr_rush.rush_pending(engine_profile_hash=engine.engine_profile_hash)

    # 現行でない profile の未着手の仕事を、最初の lease の前に終端する
    ocr_jobs.retire_other_profile_work(engine.engine_profile_hash)
    # 空きを見るときは、同時に起動したワーカーの生存の記録がそろうまで待ってから順位を読み直し、最初の仕事を取る
    if gate.min_free_mb > 0 and not stopping.wait(args.heartbeat_seconds):
        heartbeat("starting")
    while not stopping.is_set():
        decision = gate.check(getattr(engine, "loaded", False))
        if decision == ocr_memgate.RELEASE:
            idle_unload.released(engine)
        result = WorkerResult(status="memory_wait") if decision != ocr_memgate.GO else run_once(
            args.worker_id, engine=engine, job_is_current=job_is_current, load_ir=load_ir,
            resolve_source=resolve_source, resolve_asset_root=resolve_assets, publish_document=publisher,
            lease_seconds=args.lease_seconds, lease_renew_interval_seconds=args.heartbeat_seconds,
            inference_timeout_seconds=args.inference_timeout_seconds, heartbeat=heartbeat,
            should_stop=stopping.is_set,
        )
        waiting = result.status in {"idle", "memory_wait"}
        if not waiting:
            idle_unload.worked()
        if not stopping.is_set():
            heartbeat("idle")
        # 待機（idle・空きメモリ待ち）は続く間に 1 回だけ出す
        if not waiting or last_printed != result.status:
            print(canonical_json(asdict(result)), flush=True)
            last_printed = result.status
        if not waiting and args.once:
            return 0 if result.status not in {"failed", "publish_failed"} else 1
        if waiting:
            # 急ぎに譲るのは仕事が無かったときだけ（空きメモリ待ちの間は譲らない）
            yield_to_rush = rush_waiting if result.status == "idle" else None
            refresh_result = run_refresh_once(
                args.worker_id,
                engine_profile_hash=engine.engine_profile_hash,
                canonical_is_current=generation_is_current,
                resolve_generation_root=generation_root,
                publish_document=publisher,
                lease_seconds=args.lease_seconds,
                lease_renew_interval_seconds=args.heartbeat_seconds,
                heartbeat=heartbeat,
                should_stop=stopping.is_set,
                tidy=True,
                yield_to_rush=yield_to_rush,
            )
            if refresh_result.status != "idle":
                idle_unload.worked()
                if not stopping.is_set():
                    heartbeat("idle")
                print(canonical_json(asdict(refresh_result)), flush=True)
                last_printed = refresh_result.status
                if args.once:
                    return 0 if refresh_result.status != "failed" else 1
                continue
            if args.once:
                return 0
            # OCR 成功後に文書の公開だけ失敗した場合や worker 再起動後も自己修復する
            _publish_unpublished(publisher, engine.engine_profile_hash, yield_to_rush)
            if idle_unload.idle(engine):
                print(canonical_json({"status": "idle_unloaded"}), flush=True)
                if not stopping.is_set():
                    heartbeat("idle")
            stopping.wait(args.poll_seconds)
    return 0


def main(argv: list[str] | None = None) -> int:
    """隔離 Compose profile から起動する1-concurrency worker loop。"""
    # ① 引数を読む ② 合図の受け口と生存の記録を用意する ③ 使えなければ記録して終わる ④ 回す ⑤ 子と合図を戻す
    args = _parse_worker_args(argv)
    availability = ocr_engine.paddle_availability(args.paddle_cache)
    stopping = Event()
    idle_unload = IdleUnload(_idle_unload_seconds())
    gate = ocr_memgate.MemGate()

    def request_stop(_signum: int, _frame: Any) -> None:
        stopping.set()

    previous_sigterm = signal.signal(signal.SIGTERM, request_stop)
    previous_sigint = signal.signal(signal.SIGINT, request_stop)
    heartbeat = _heartbeat_recorder(args.worker_id, availability, idle_unload, gate, args.heartbeat_seconds)
    heartbeat("starting" if availability.available else "unavailable")
    if not availability.available:
        print(canonical_json(asdict(availability)), flush=True)
        signal.signal(signal.SIGTERM, previous_sigterm)
        signal.signal(signal.SIGINT, previous_sigint)
        return 2
    engine = ocr_engine.PaddleProcessSupervisor(args.paddle_cache)
    callbacks = _runtime_callbacks()
    try:
        return _worker_loop(args, engine, callbacks, heartbeat, stopping, idle_unload, gate)
    finally:
        engine.close()
        try:
            heartbeat("stopping")
        finally:
            signal.signal(signal.SIGTERM, previous_sigterm)
            signal.signal(signal.SIGINT, previous_sigint)


if __name__ == "__main__":
    raise SystemExit(main())
