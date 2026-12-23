"""管理画面の非同期処理。単一 Web プロセスで実行し、監査記録から直近の結果を復元する。"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from datetime import UTC, datetime

from . import infinity_checks, ops_checks, ops_resources, ops_schedule, ops_stop, store
from .store.settings import pinned_system_settings

_log = logging.getLogger("sherpa")
_KINDS = ("system", "model", "disk")
_guard = threading.Lock()
_latest: dict[str, dict | None] = {}
_ERRORS = {"failed": "処理を完了できませんでした。設定と監査記録を確認してください。",
           "interrupted": "処理が中断されました。完了した項目を確認してください。"}


def _now():
    return datetime.now(UTC).isoformat()


def _restore(kind):
    rows = store.list_audit(action="admin.background." + kind, limit=1)
    if not rows:
        return None
    run = dict(rows[0]["detail"])
    if (run.get("kind") != kind or not isinstance(run.get("run_id"), str)
            or not isinstance(run.get("total"), int) or not 1 <= run["total"] <= 100
            or run.get("state") not in ("running", "interrupted", "completed", "failed", "cancelled")):
        raise ValueError("処理の記録を確認できません")
    steps = store.list_audit(action="admin.background.item", resource_id=run["run_id"], limit=run["total"])
    run["results"] = [row["detail"] for row in reversed(steps)]
    if any(not isinstance(r, dict) or not isinstance(r.get("label"), str)
           or ("bytes" not in r if kind == "disk" else not ops_checks.valid_result(r))
           for r in run["results"]):
        raise ValueError("処理項目の記録を確認できません")
    if run["state"] == "running":
        run.update(state="interrupted", error=_ERRORS["interrupted"])
    return run


def status():
    unavailable = []
    for kind in _KINDS:
        with _guard:
            if kind in _latest:
                continue
        try:
            saved = _restore(kind)
        except Exception:
            unavailable.append(kind)
            continue
        with _guard:
            _latest.setdefault(kind, saved)
    with _guard:
        missing = [kind for kind in unavailable if kind not in _latest]
        return {**_latest, "unavailable": missing} if missing else _latest.copy()


def cancel(run_id, uid):
    with _guard:
        for kind, run in _latest.items():
            if run and run["run_id"] == run_id and run["state"] in ("running", "cancelling"):
                if run["state"] == "cancelling":
                    return run
                _latest[kind] = updated = {**run, "state": "cancelling"}
                break
        else:
            return None
    store.audit(uid, "admin.background.cancel", "background", run_id, detail={"kind": kind})
    return updated


class _Job:
    """設定や送信先の鍵は公開する実行状態・監査記録に含めない。"""

    def __init__(self, uid, kind, total, **target):
        self.uid = uid
        self.kind = kind
        self.run_id = uuid.uuid4().hex
        self.start = {"run_id": self.run_id, "kind": kind, "state": "running", "started_at": _now(),
                      "finished_at": None, "total": total, "current": None, "error": None, **target}

    def _record(self, state):
        store.audit(self.uid, "admin.background." + self.kind, "background", self.run_id,
                    detail=state, outcome="failure" if state["state"] == "failed" else "success")

    def launch(self, task, lock):
        initial = {**self.start, "results": []}
        self._record(self.start)
        with _guard:
            _latest[self.kind] = initial
        try:
            ops_stop.start("admin-" + self.kind, self._work, task, lock)
        except Exception:
            self._finish("failed")
            raise
        return initial

    def cancelled(self):
        with _guard:
            return ops_stop.stopping() or _latest[self.kind]["state"] == "cancelling"

    def begin(self, label):
        with _guard:
            run = _latest[self.kind]
            if ops_stop.stopping() or run["state"] == "cancelling":
                return False
            _latest[self.kind] = {**run, "current": label}
            return True

    def append(self, row, current=None):
        store.audit(self.uid, "admin.background.item", "background", self.run_id, detail=row)
        with _guard:
            run = _latest[self.kind]
            _latest[self.kind] = {**run, "results": [*run["results"], row], "current": current}

    def _finish(self, state):
        final = {**self.start, "state": state, "finished_at": _now(), "error": _ERRORS.get(state)}
        try:
            self._record(final)
        except Exception:
            _log.error("管理画面の処理の終了を記録できません run_id=%s", self.run_id)
            final.update(state="failed", error="終了を記録できませんでした。監査記録を確認してください。")
        with _guard:
            _latest[self.kind] = {**final, "results": _latest[self.kind]["results"]}

    def _work(self, task, lock):
        try:
            try:
                state = task()
            except Exception:
                _log.error("管理画面の処理に失敗しました kind=%s run_id=%s", self.kind, self.run_id)
                state = "failed"
            self._finish(state)
        finally:
            lock.release()


def start_disk(uid):
    lock = ops_resources._disk_lock
    if not lock.acquire(blocking=False):
        raise ops_resources.Measuring("別の計測が進行中です")
    try:
        ops_resources.ensure_disk_idle()
        targets = ops_resources.disk_targets()
        job = _Job(uid, "disk", len(targets))

        def measure():
            for label, path in targets.items():
                if not job.begin(label):
                    return "interrupted" if ops_stop.stopping() else "cancelled"
                size = ops_resources.measure_disk_target(path, job.cancelled)
                if job.cancelled():
                    return "interrupted" if ops_stop.stopping() else "cancelled"
                job.append({"label": label, "bytes": size})
            return "completed"

        return job.launch(measure, lock)
    except Exception:
        lock.release()
        raise


def start_checks(ids, include_paid, uid, *, settings=None, model=None, connection=None, items=None, on_complete=None):
    """`items` は呼び出し元が登録と照合した、項目ごとに相手（`target`）を持つ確認。`ids` の代わりに渡す。"""
    if items:
        ids = [item["id"] for item in items]
    if model is not None:
        ops_checks.validate_model_ids(ids)
    selected = items or ops_checks.select_items(ids, model=model is not None)
    if not ops_checks.running.acquire(blocking=False):
        raise ops_checks.Busy()
    try:
        if model is None:
            if settings is None:
                settings = store.get_system_settings()
            target = {"tool_id": selected[0]["id"]} if len(selected) == 1 and selected[0]["path"] == "tools" else {}
            job = _Job(uid, "system", len(selected), **target)
        else:
            job = _Job(uid, "model", len(selected), model=model, connection=connection)
        defaults = store.get_system_run_settings()
        conditions = {**ops_checks._conditions(settings), "source": job.kind, "include_paid": include_paid}
        run = {"run_id": job.run_id, "started_at": job.start["started_at"], "conditions": conditions}
        if model is not None:
            run.update(model=model, connection=connection)
        targets = {"targets": [{"id": item["id"], **item["target"]} for item in items]} if items else {}
        store.audit(uid, "admin.ops.start", "connectivity", job.run_id,
                    detail={**run, "ids": list(dict.fromkeys(ids)), **targets})

        def check():
            with pinned_system_settings(settings):
                return _check_items(job, run, selected, settings, defaults, on_complete)

        return job.launch(check, ops_checks.running)
    except Exception:
        ops_checks.running.release()
        raise


def _check_items(job, run, selected, settings, defaults, on_complete):
    started = time.monotonic()
    results = []
    state = "completed"

    def labels(items):
        return " ／ ".join(item["label"] for item in items) or None

    def check(item):
        target = item.get("target")
        chosen = {**settings, infinity_checks.TARGET: {**target, "registered_only": True}} if target else settings
        row, = ops_checks.checked_rows(item["path"], [item], run["conditions"]["include_paid"], job.uid, chosen, defaults)
        return {**row, "target": target} if target else row

    def record(row, active):
        if not ops_stop.stopping():
            job.append(row, labels(active))
            results.append(row)

    try:
        ops_schedule.run(selected, lambda items: job.begin(labels(items)), check, record)
        if job.cancelled():
            state = "interrupted" if ops_stop.stopping() else "cancelled"
    except Exception:
        state = "failed"
        raise
    finally:
        run.update(state=state, total=len(selected), results=results, elapsed_ms=int((time.monotonic() - started) * 1000))
        store.audit(job.uid, "admin.ops.result", "connectivity", job.run_id, detail=run)
    if results and on_complete:
        on_complete(run)
    return state
