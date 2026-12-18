"""`sherpa/ingest/ocr_worker.py` の `run_once`・`run_refresh_once`・`main` の出力の固定のケース。

DB（`ocr_jobs`・`ocr_refresh_runs`・`ocr_documents`・`ocr_switch`（先読みの取り出しを含む）・`ocr_priority.context_for`）・時計・合図・待ちは、呼ばれた順と引数を溜める偽物に差し替える。
戻り値・例外と合わせて、DB の呼び出し・公開・生存の記録・ログ・標準出力を 1 本の列で持つ。
"""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import io
import json
import types
from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
from pathlib import Path

from _function_golden import LogCapture

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "fixtures/eval/excel_ja/inputs/JPX-015.xlsx"
GENERATION = "c" * 64


def _mods():
    from sherpa.ingest import evidence, evidence_ir, ocr_router, ocr_worker
    return evidence, evidence_ir, ocr_router, ocr_worker


def targets():
    return [_mods()[3]]


@contextmanager
def _patched(pairs):
    saved = []
    try:
        for obj, name, value in pairs:
            saved.append((obj, name, getattr(obj, name)))
            setattr(obj, name, value)
        yield
    finally:
        for obj, name, value in reversed(saved):
            setattr(obj, name, value)


def _v(value):
    """記録に載せる形へ（大きい本文は hash・関数は印・dataclass は名前と中身）。"""
    _, _, ocr_router, _ = _mods()
    if isinstance(value, ocr_router.OCRRouteManifest):
        return {"manifest": value.source_rel_path, "statuses": [d.status for d in value.decisions]}
    if is_dataclass(value) and not isinstance(value, type):
        return {type(value).__name__: _v(asdict(value))}
    if isinstance(value, dict):
        return {k: (_digest(x) if k in {"result_payload", "route_input"} else _v(x)) for k, x in value.items()}
    if isinstance(value, (list, tuple)):
        return [_v(x) for x in value]
    if isinstance(value, Path):
        return value.as_posix()
    if callable(value):
        return getattr(value, "label", None) or getattr(value, "__name__", "<callable>")
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return f"<{type(value).__name__}>"


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]


class _Rec:
    """呼ばれた順の列。`fn(name, *results)` は結果を順に返す（最後の値を使い回す・例外は投げる）。"""

    def __init__(self):
        self.events: list = []

    def fn(self, name, *results):
        queue = list(results)

        def call(*args, **kwargs):
            self.events.append([name, _v(list(args)), _v(kwargs)])
            result = queue.pop(0) if len(queue) > 1 else (queue[0] if queue else None)
            if isinstance(result, BaseException):
                raise result
            return result(*args, **kwargs) if callable(result) else result
        call.label = f"<{name}>"
        return call

    def flag(self, name, *results):
        """引数を持たない呼び出し（合図・止めるかの問い）。"""
        inner = self.fn(name, *results)

        def flag():
            return inner()
        flag.label = f"<{name}>"
        return flag


class _Clock:
    """呼ぶたびに `step` 秒進む時計。"""

    def __init__(self, step=1.0):
        self.now, self.step, self.calls = 0.0, step, 0

    def __call__(self):
        self.calls += 1
        self.now += self.step
        return self.now


_REFRESH_RUN_NAMES = frozenset({
    "renew_refresh_run", "update_refresh_run_progress", "complete_refresh_run", "fail_refresh_run",
    "pause_refresh_run", "mark_refresh_run_stale",
})
_DOCUMENT_NAMES = frozenset({"needs_publication", "list_unpublished_documents"})


def _db(rec, mapping):
    _, _, _, ocr_worker = _mods()
    pairs = []
    for name, results in mapping.items():
        owner = ocr_worker.ocr_switch if name in {"lease_next", "lease_refresh_run", "enabled"} else ocr_worker.ocr_jobs
        if name in _REFRESH_RUN_NAMES:
            owner = ocr_worker.ocr_refresh_runs
        elif name in _DOCUMENT_NAMES:
            owner = ocr_worker.ocr_documents
        if name == "context_for":
            owner = ocr_worker.ocr_priority
        if name == "rush_pending":
            owner = ocr_worker.ocr_rush
        pairs.append((owner, name, rec.fn(name, *results)))
    return pairs


# ===== run_once =====

class _Engine:
    """推論の偽物。`raises` があれば推論で投げる・`monitored` なら見張りつきの口を持つ。"""

    def __init__(self, rec, *, raises=None, profile=None):
        _, _, _, ocr_worker = _mods()
        self.rec, self.raises = rec, raises
        self.engine_profile_hash = profile or ocr_worker.ocr_engine.profile_hash()
        self.model_revision = ocr_worker.ocr_engine.profile_hash()

    def predict(self, image_bytes, *, media_type):
        _, _, _, ocr_worker = _mods()
        self.rec.events.append(["predict", media_type, len(image_bytes)])
        if self.raises is not None:
            raise self.raises
        return ocr_worker.ocr_engine.OCRPrediction([ocr_worker.ocr_engine.EngineLine(text=" A_01 ", confidence=0.92, bbox=[1, 2, 30, 40],
                                                               line_id="0")])


class _MonitoredEngine(_Engine):
    def predict_monitored(self, image_bytes, *, media_type, timeout_seconds, on_tick):
        self.rec.events.append(["predict_monitored", media_type, timeout_seconds])
        on_tick()
        return self.predict(image_bytes, media_type=media_type)


def _route(tmp: Path, *, source_rel_path="excel/JPX-015.xlsx"):
    evidence, _, ocr_router, ocr_worker = _mods()
    ir = evidence.extract(SOURCE)
    asset_root = tmp / "assets"
    evidence.extract_assets(SOURCE, ir, asset_root)
    manifest = ocr_router.build_manifest(ir, source_rel_path=source_rel_path,
                                         assets=ocr_router.inventory_assets(asset_root))
    decision = next(item for item in manifest.decisions if item.status == "selected")
    job = {
        "id": 41, "world": "world-a", "source_rel_path": source_rel_path,
        "source_content_hash": manifest.source_content_hash, "route_manifest_hash": manifest.route_manifest_hash,
        "route_input": asdict(decision), "engine_profile_hash": ocr_worker.ocr_engine.profile_hash(), "lease_token": "tok",
    }
    return ir, asset_root, job


def _run_once(*, job_edit=None, engine=None, current=(True,), load_ir=None, db=None, publish=(None,),
              kwargs=None, stop=(False,), clock_step=1.0, cached=None, source_rel_path="excel/JPX-015.xlsx"):
    """1 件の仕事を流す。`db` は既定の DB の結果に重ねる。"""
    def case(tmp):
        _, _, _, ocr_worker = _mods()
        ocr_worker.ocr_input._clear_read_caches()
        rec = _Rec()
        ir, asset_root, job = _route(tmp, source_rel_path=source_rel_path)
        if job_edit is not None:
            job = job_edit(job)
        put_result = (lambda *args, **kw: {"result_payload": args[-1]},)
        mapping = {
            "lease_next": (job,), "renew_lease": (True,), "get_cached_result": (cached,),
            "put_cached_result_for_lease": put_result, "complete_job": ({**job, "status": "succeeded"},),
            "mark_stale": (None,), "fail_job": ({**job, "status": "failed"},),
            "cancel_unsupported_image_job": ({**job, "status": "cancelled"},),
            "needs_publication": (True,),
        }
        mapping.update(db or {})
        clock = _Clock(clock_step)
        publisher = rec.fn("publish", *publish)
        options = {"publish_document": publisher,
                   "heartbeat": rec.fn("heartbeat"), "should_stop": rec.flag("should_stop", *stop)}
        options.update(kwargs or {})
        with _patched([*_db(rec, mapping), (ocr_worker, "time", types.SimpleNamespace(monotonic=clock))]), \
                LogCapture() as logs:
            try:
                result = ocr_worker.run_once(
                    "worker-1", engine=(engine or _MonitoredEngine)(rec),
                    job_is_current=rec.fn("job_is_current", *current),
                    load_ir=load_ir(rec) if load_ir else rec.fn("load_ir", ir),
                    resolve_source=rec.fn("resolve_source", SOURCE),
                    resolve_asset_root=rec.fn("resolve_asset_root", asset_root), **options,
                )
                out = {"result": asdict(result)}
            except Exception as exc:
                out = {"raises": type(exc).__name__, "message": str(exc)}
        return {**out, "events": rec.events, "logs": logs, "clock_calls": clock.calls}
    return case


def _raising_load(exc):
    return lambda rec: rec.fn("load_ir", exc)


def _engine_raising(exc):
    return lambda rec: _MonitoredEngine(rec, raises=exc)


def _row(status):
    return {"id": 41, "world": "world-a", "source_rel_path": "excel/JPX-015.xlsx", "status": status}


def _err(name, message="boom"):
    return getattr(_mods()[3], name)(message)


RUN_ONCE_CASES = {
    "run_once/idle": _run_once(db={"lease_next": (None,)}),
    "run_once/bad_timeout": _run_once(kwargs={"inference_timeout_seconds": 0}),
    "run_once/bad_lease": _run_once(kwargs={"lease_seconds": 0}),
    "run_once/bad_interval": _run_once(kwargs={"lease_seconds": 10, "lease_renew_interval_seconds": 10}),
    "run_once/succeeded_monitored": _run_once(kwargs={"lease_renew_interval_seconds": 3.0,
                                                      "inference_timeout_seconds": 42.0}),
    "run_once/succeeded_plain_engine": _run_once(engine=_Engine, clock_step=0.5),
    "run_once/plain_engine_too_slow": _run_once(engine=_Engine, clock_step=700.0,
                                                kwargs={"lease_seconds": 90, "inference_timeout_seconds": 600}),
    "run_once/cache_hit": _run_once(cached={"result_payload": {"schema": "ocr-engine-lines-v1", "observations": [
        {"text": "CACHE_01", "confidence": 0.5, "bbox": [1, 1, 20, 20], "line_id": "c"}]}}),
    "run_once/not_published_when_not_ready": _run_once(db={"needs_publication": (False,)}),
    "run_once/no_publisher": _run_once(kwargs={"publish_document": None}),
    "run_once/stale_before_reading": _run_once(current=(False,)),
    "run_once/stale_after_inference": _run_once(current=(True, False)),
    "run_once/stale_after_inference_cache_hit": _run_once(current=(True, False), cached={"result_payload": {
        "schema": "ocr-engine-lines-v1", "observations": []}}),
    "run_once/profile_mismatch": _run_once(job_edit=lambda job: {**job, "engine_profile_hash": "sha256:other"}),
    "run_once/route_not_selected": _run_once(job_edit=lambda job: {**job, "route_input": {
        **job["route_input"], "status": "excluded"}}, db={"fail_job": (_row("queued"),)}),
    "run_once/sensitive_source": _run_once(source_rel_path="secret/credentials.PNG"),
    "run_once/cache_commit_lost": _run_once(db={"put_cached_result_for_lease": (None,)}),
    "run_once/cache_commit_returns_stored": _run_once(db={"put_cached_result_for_lease": ({"result_payload": {
        "schema": "ocr-engine-lines-v1", "observations": [
            {"text": "STORED_01", "confidence": 0.7, "bbox": [2, 2, 9, 9], "line_id": "s"}]}},)}),
    "run_once/complete_lost": _run_once(db={"complete_job": (None,)}),
    "run_once/complete_lost_cache_hit": _run_once(db={"complete_job": (None,)}, cached={"result_payload": {
        "schema": "ocr-engine-lines-v1", "observations": []}}),
    "run_once/publish_failed": _run_once(publish=(RuntimeError("pointer"),)),
    "run_once/lease_lost_first_tick": _run_once(db={"renew_lease": (False,)}),
    "run_once/lease_lost_before_complete": _run_once(db={"renew_lease": (True, True, True, False)}),
    "run_once/stopping": _run_once(stop=(False, False, True)),
    "run_once/stopping_at_once": _run_once(stop=(True,)),
    "run_once/unsupported_published": _run_once(load_ir=_raising_load(_err("OCRUnsupportedImageError"))),
    "run_once/unsupported_cancel_lost": _run_once(load_ir=_raising_load(_err("OCRUnsupportedImageError")),
                                                  db={"cancel_unsupported_image_job": (None,)}),
    "run_once/unsupported_publish_raises": _run_once(load_ir=_raising_load(_err("OCRUnsupportedImageError")),
                                                     publish=(RuntimeError("pointer"),)),
    "run_once/worker_error_failed": _run_once(load_ir=_raising_load(_err("OCRResourceExhaustedError", "killed"))),
    "run_once/worker_error_retryable": _run_once(load_ir=_raising_load(_err("OCRInferenceProcessError", "exit")),
                                                 db={"fail_job": (_row("queued"),)}),
    "run_once/worker_error_fail_lost": _run_once(load_ir=_raising_load(_err("OCRWorkerError")),
                                                 db={"fail_job": (None,)}),
    "run_once/worker_error_publish_raises": _run_once(load_ir=_raising_load(_err("OCRBindingError")),
                                                      publish=(RuntimeError("pointer"),)),
    "run_once/timeout_failed": _run_once(engine=_engine_raising(TimeoutError("slow"))),
    "run_once/timeout_requeued": _run_once(engine=_engine_raising(TimeoutError("slow")),
                                           db={"fail_job": (_row("queued"),)}),
    "run_once/timeout_publish_raises": _run_once(engine=_engine_raising(TimeoutError("slow")),
                                                 publish=(RuntimeError("pointer"),)),
    "run_once/oom_failed": _run_once(engine=_engine_raising(MemoryError("oom")),
                                     db={"fail_job": (_row("failed"),)}),
    "run_once/oom_not_failed_not_published": _run_once(engine=_engine_raising(MemoryError("oom")),
                                                       db={"fail_job": (_row("queued"),)}),
    "run_once/oom_fail_lost": _run_once(engine=_engine_raising(MemoryError("oom")), db={"fail_job": (None,)}),
    "run_once/oom_publish_raises": _run_once(engine=_engine_raising(MemoryError("oom")),
                                             publish=(RuntimeError("pointer"),)),
    "run_once/engine_failure_failed": _run_once(engine=_engine_raising(ValueError("secret detail"))),
    "run_once/engine_failure_requeued": _run_once(engine=_engine_raising(ValueError("x")),
                                                  db={"fail_job": (_row("queued"),)}),
    "run_once/engine_failure_publish_raises": _run_once(engine=_engine_raising(KeyError("x")),
                                                        publish=(RuntimeError("pointer"),)),
}


# ===== run_refresh_once =====

def _refresh_root(tmp: Path, *, sensitive=True):
    """route manifest 3 つ（選ぶ・資産の無い・秘匿名）と証跡を置いた世代のフォルダ。"""
    evidence, evidence_ir, ocr_router, _ = _mods()
    ir = evidence.extract(SOURCE)
    asset_root = tmp / "assets"
    evidence.extract_assets(SOURCE, ir, asset_root)
    root = tmp / "canonical"
    assets = ocr_router.inventory_assets(asset_root)
    unreadable = [dataclasses.replace(binding, raster_readable=False) for binding in assets]
    sources = {"a/one.xlsx": assets, "b/two.xlsx": [], "c/three.xlsx": unreadable}
    if sensitive:
        sources["a/credentials.xlsx"] = []
    for rel, assets in sources.items():
        route = root / f"{rel}.ocr_route.json"
        route.parent.mkdir(parents=True, exist_ok=True)
        route.write_text(ocr_router.to_json_str(ocr_router.build_manifest(ir, source_rel_path=rel, assets=assets)),
                         encoding="utf-8")
        (root / f"{rel}.evidence.json").write_text(evidence_ir.to_json_str(ir), encoding="utf-8")
    return root


def _run_refresh(*, run_edit=None, current=(True,), db=None, stop=(False,), kwargs=None, root_edit=None,
                 clock_step=1.0, resolve=None):
    def case(tmp):
        _, _, _, ocr_worker = _mods()
        rec = _Rec()
        root = _refresh_root(tmp)
        if root_edit is not None:
            root_edit(root)
        run = {"id": 7, "world": "world-a", "canonical_generation_id": GENERATION,
               "engine_profile_hash": ocr_worker.ocr_engine.profile_hash(), "lease_token": "rtok", "cursor_rel_path": None}
        if run_edit is not None:
            run = run_edit(run)
        mapping = {
            "lease_refresh_run": (run,), "renew_refresh_run": (True,), "enabled": (True,),
            "context_for": (ocr_worker.ocr_priority.WorldContext(),),
            "enqueue_manifest_jobs": (lambda world, manifest, **kw: [{"id": i} for i, d in enumerate(
                manifest.decisions) if d.status == "selected"],),
            "update_refresh_run_progress": (True,), "complete_refresh_run": ({**run, "status": "completed"},),
            "mark_refresh_run_stale": (None,), "pause_refresh_run": (None,), "fail_refresh_run": (None,),
            "needs_publication": (True,),
        }
        mapping.update(db or {})
        clock = _Clock(clock_step)
        options = {"heartbeat": rec.fn("heartbeat"), "should_stop": rec.flag("should_stop", *stop),
                   "publish_document": rec.fn("publish")}
        options.update(kwargs or {})
        with _patched([*_db(rec, mapping), (ocr_worker, "time", types.SimpleNamespace(monotonic=clock))]), \
                LogCapture() as logs:
            try:
                result = ocr_worker.run_refresh_once(
                    "worker-1", engine_profile_hash=ocr_worker.ocr_engine.profile_hash(),
                    canonical_is_current=rec.fn("canonical_is_current", *current),
                    resolve_generation_root=rec.fn("resolve_generation_root", resolve or root), **options,
                )
                out = {"result": asdict(result)}
            except Exception as exc:
                out = {"raises": type(exc).__name__, "message": str(exc)}
        return {**out, "events": rec.events, "logs": logs, "clock_calls": clock.calls}
    return case


def _drop_evidence(root: Path):
    (root / "b/two.xlsx.evidence.json").unlink()


REFRESH_CASES = {
    "refresh/idle": _run_refresh(db={"lease_refresh_run": (None,)}),
    "refresh/bad_interval": _run_refresh(kwargs={"lease_seconds": 5, "lease_renew_interval_seconds": 5}),
    "refresh/bad_lease": _run_refresh(kwargs={"lease_seconds": 0}),
    "refresh/completed": _run_refresh(),
    "refresh/completed_renews_often": _run_refresh(kwargs={"lease_renew_interval_seconds": 2.0}, clock_step=1.5),
    "refresh/after_cursor": _run_refresh(run_edit=lambda run: {**run, "cursor_rel_path": "a/one.xlsx.ocr_route.json"}),
    "refresh/stale_before": _run_refresh(current=(False,)),
    "refresh/stale_after": _run_refresh(current=(True, False)),
    "refresh/profile_mismatch": _run_refresh(run_edit=lambda run: {**run, "engine_profile_hash": "sha256:other"}),
    "refresh/evidence_missing": _run_refresh(root_edit=_drop_evidence),
    "refresh/enqueue_lost": _run_refresh(db={"enqueue_manifest_jobs": ([{"id": 1}], None)}),
    "refresh/progress_lost": _run_refresh(db={"update_refresh_run_progress": (True, False)}),
    "refresh/switched_off": _run_refresh(db={"enabled": (True, False)}),
    "refresh/stopping": _run_refresh(stop=(False, False, False, True)),
    "refresh/lease_lost_first_tick": _run_refresh(db={"renew_refresh_run": (False,)}),
    "refresh/complete_lost": _run_refresh(db={"complete_refresh_run": (None,)}),
    "refresh/generic_failure": _run_refresh(resolve=RuntimeError("root gone")),
}


# ===== main =====

class _IdleUnload:
    """待ちでのモデルの手放し。`unloads` の順に手放したかを返す。"""

    def __init__(self, rec, seconds, unloads):
        self.rec, self.plan, self.unloaded = rec, list(unloads), False
        rec.events.append(["idle_unload", seconds])

    def worked(self):
        self.rec.events.append(["worked"])
        self.unloaded = False

    def idle(self, engine):
        released = self.plan.pop(0) if self.plan else False
        self.rec.events.append(["idle?", type(engine).__name__, released])
        self.unloaded = self.unloaded or released
        return released


class _Event:
    """止める合図。待ちは記録してすぐ返す。"""

    def __init__(self, rec):
        self.rec, self._set = rec, False

    def set(self):
        self._set = True

    def is_set(self):
        return self._set

    def wait(self, timeout=None):
        self.rec.events.append(["wait", timeout])
        return self._set


def _main(argv, *, results=(), refresh=(), unpublished=([],), available=True, current=(True,), unloads=(),
          callbacks_error=None):
    """`results`・`refresh` は `run_once`・`run_refresh_once` が順に返す状態。尽きたら止める合図を出して止める。"""
    def case(tmp):
        _, _, _, ocr_worker = _mods()
        rec = _Rec()
        handlers: dict = {}
        events: dict = {}

        def fake_signal(signum, handler):
            rec.events.append(["signal", int(signum), getattr(handler, "__name__", str(handler))])
            previous = handlers.get(signum, f"prev-{int(signum)}")
            handlers[signum] = handler
            return previous

        def stop_after(seq, kind, result_type):
            queue = list(seq)

            def call(*args, **kwargs):
                rec.events.append([kind, _v(list(args)), _v(kwargs), kwargs["should_stop"]()])
                if not queue:
                    handlers[15](15, None)
                    return result_type(status="stopping")
                item = queue.pop(0)
                if isinstance(item, BaseException):
                    raise item
                return result_type(status=item)
            return call

        def make_event():
            events["stop"] = _Event(rec)
            return events["stop"]

        class _Supervisor:
            engine_profile_hash = ocr_worker.ocr_engine.profile_hash()

            def __init__(self, cache_home):
                rec.events.append(["supervisor", cache_home])

            def close(self):
                rec.events.append(["close"])

        availability = ocr_worker.ocr_engine.OCRAvailability(
            available=available, unavailable_reason=None if available else "offline_model_missing",
            model_hashes_valid=available, cache_home="/cache", paddleocr_version="3.7.0",
            paddlepaddle_version="3.3.0", pypdfium2_version="5.11.0", pillow_version="12.3.0",
            model_hashes={"m": "h"}, engine_profile_hash=ocr_worker.ocr_engine.profile_hash())
        callbacks = (rec.fn("current", *current), rec.fn("job_is_current"), rec.fn("load_ir"), rec.fn("resolve_source"),
                     rec.fn("resolve_assets"), rec.fn("generation_root"), rec.fn("publisher"))
        def beat(worker_id, **kwargs):
            first = not any(event[0] == "heartbeat" for event in rec.events)
            rec.events.append(["heartbeat", worker_id, _v(kwargs) if first else
                               [kwargs["status"], kwargs["metadata"]["idle_unloaded"]]])
            return {}

        mapping = {"retire_other_profile_work": ({},), "list_unpublished_documents": unpublished,
                   "rush_pending": (False,)}
        real_gate = ocr_worker.ocr_memgate.MemGate
        pairs = [
            *_db(rec, mapping), (ocr_worker.ocr_jobs, "record_worker_heartbeat", beat),
            (ocr_worker.signal, "signal", fake_signal), (ocr_worker, "Event", make_event),
            (ocr_worker.ocr_engine, "paddle_availability", rec.fn("paddle_availability", availability)),
            (ocr_worker.ocr_engine, "PaddleProcessSupervisor", _Supervisor),
            (ocr_worker, "_runtime_callbacks", rec.fn("runtime_callbacks", callbacks_error or callbacks)),
            (ocr_worker, "_idle_unload_seconds", lambda: 300),
            (ocr_worker, "IdleUnload", lambda seconds: _IdleUnload(rec, seconds, unloads)),
            (ocr_worker.ocr_memgate, "MemGate", lambda: real_gate(min_free_mb=0)),
            (ocr_worker, "run_once", stop_after(results, "run_once", ocr_worker.WorkerResult)),
            (ocr_worker, "run_refresh_once", stop_after(refresh, "run_refresh_once", ocr_worker.RefreshWorkerResult)),
        ]
        stdout, stderr = io.StringIO(), io.StringIO()
        with _patched(pairs), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                out = {"returns": ocr_worker.main(argv)}
            except RuntimeError as exc:
                out = {"raises": type(exc).__name__, "message": str(exc)}
            except SystemExit as exc:
                out = {"exit": exc.code}
        return {**out, "events": rec.events, "stdout": stdout.getvalue().splitlines(),
                "stderr": [line.partition("error: ")[2] for line in stderr.getvalue().splitlines()[-1:]]}
    return case


_ID = ["--worker-id", "w-1", "--poll-seconds", "0.25"]

MAIN_CASES = {
    "main/bad_poll": _main(["--poll-seconds", "0"]),
    "main/bad_heartbeat": _main(["--lease-seconds", "10", "--heartbeat-seconds", "10"]),
    "main/bad_lease": _main(["--lease-seconds", "0"]),
    "main/bad_timeout": _main(["--inference-timeout-seconds", "601"]),
    "main/unavailable": _main(_ID, available=False),
    "main/once_succeeded": _main([*_ID, "--once"], results=["succeeded"]),
    "main/once_failed": _main([*_ID, "--once"], results=["failed"]),
    "main/once_publish_failed": _main([*_ID, "--once"], results=["publish_failed"]),
    "main/once_refresh_completed": _main([*_ID, "--once"], results=["idle"], refresh=["refresh_completed"]),
    "main/once_refresh_failed": _main([*_ID, "--once"], results=["idle"], refresh=["failed"]),
    "main/once_all_idle": _main([*_ID, "--once"], results=["idle"], refresh=["idle"]),
    "main/loop": _main([*_ID, "--lease-seconds", "60", "--heartbeat-seconds", "5", "--inference-timeout-seconds", "30"],
                       results=["idle", "succeeded", "idle", "idle", "stale"], refresh=["idle", "refresh_completed", "idle"],
                       unpublished=([{"world": "w1", "source_rel_path": "a.png", "engine_profile_hash": "sha256:p"},
                                     {"world": "w2", "source_rel_path": "b.png", "engine_profile_hash": "sha256:p"},
                                     {"world": "w3", "source_rel_path": "c.png", "engine_profile_hash": "sha256:p"}], []),
                       current=(False, True), unloads=(False, True)),
    "main/runtime_callbacks_fail": _main(_ID, results=["succeeded"], callbacks_error=RuntimeError("bad OCR root")),
    "main/crash_after_unload": _main(_ID, results=["idle", RuntimeError("db down")], refresh=["idle"], unloads=(True,)),
}

CASES = {**RUN_ONCE_CASES, **REFRESH_CASES, **MAIN_CASES}
