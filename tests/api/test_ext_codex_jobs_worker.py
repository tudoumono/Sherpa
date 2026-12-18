"""Codex ジョブ: 回答のワーカーの側の取消・停止と、回答のワーカーが居ないときの受付（要 Postgres・偽 codex は外部境界）。"""
from __future__ import annotations

import threading
import time

import pytest

import test_ext_codex_jobs as base
from sherpa import app_version, codex_jobs_worker, store
from sherpa.store import codex_jobs as store_jobs
from test_ext_codex_jobs import _cancel, _db, _keyed, _submit, _submit_job, fake_codex  # noqa: F401  (autouse fixture・fixture を再利用)

_BLOCKING_CODEX = r'''#!/usr/bin/env python3
import json
import sys
import threading
import time

args = sys.argv[1:]
if args[:2] == ["login", "status"]:
    print("Logged in")
    sys.exit(0)
print(json.dumps({"type": "thread.started", "thread_id": "SID-CODEXJOB-BLOCK"}), flush=True)
open(MARK, "w").close()
time.sleep(60)
'''


@pytest.fixture
def blocking_codex(tmp_path, monkeypatch):
    """起動したら印のファイルを作り、止められるまで返らない偽 codex。"""
    mark = tmp_path / "codex-started"
    monkeypatch.setattr(base, "_FAKE_CODEX_PY", _BLOCKING_CODEX.replace("MARK", repr(str(mark))))
    gen = base.fake_codex.__wrapped__(tmp_path, monkeypatch) if hasattr(base.fake_codex, "__wrapped__") else None
    if gen is None:
        pytest.skip("fixture wrapper unavailable")
    next(gen)
    try:
        yield mark
    finally:
        next(gen, None)


def _until(cond, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.05)
    return False


def _slot_held(job_id: str) -> bool:
    with store._connect() as c:
        return c.execute("SELECT 1 FROM codex_job_slots WHERE job_id=%s", (job_id,)).fetchone() is not None


def _start_blocked_job(mark, label: str) -> tuple[dict, str]:
    issued = _keyed(label, with_destination=False)
    job_id = _submit_job(issued["key"], label)
    codex_jobs_worker.dispatch_cycle()
    assert _until(mark.exists), "偽 codex が起動しなかった"
    with store._connect() as c:
        owner = c.execute("SELECT claimed_by FROM codex_jobs WHERE id=%s", (job_id,)).fetchone()["claimed_by"]
    assert owner == codex_jobs_worker._owner
    return issued, job_id


@pytest.mark.slow
def test_cancel_reaches_the_running_job_through_the_db(blocking_codex):
    """API の取消が DB で `cancelled` を確定すると、ワーカーの側が状態を読んで停止の合図を立て、Codex を止めて枠を返す。"""
    issued, job_id = _start_blocked_job(blocking_codex, "cj-cancel-run")
    entry = codex_jobs_worker._running[job_id]
    assert _cancel(job_id, issued["key"]).json()["status"] == "cancelled"
    assert entry.stop_event.wait(5), "取消がワーカーの側の停止の合図にならない"
    entry.thread.join(15)
    assert not entry.thread.is_alive()
    assert store_jobs.get_job(job_id)["status"] == "cancelled"
    assert not _slot_held(job_id)


@pytest.mark.slow
def test_worker_stop_ends_running_job_as_interrupted_and_keeps_cancel(blocking_codex):
    """ワーカーの停止で、実行中のジョブは `failed(interrupted)` で終わる（`cancelled` にしない）。取消と停止が重なったときは `cancelled` のまま。"""
    _issued, stopped = _start_blocked_job(blocking_codex, "cj-stop")
    codex_jobs_worker.stop_dispatch()
    assert codex_jobs_worker.wait_jobs(time.monotonic() + 15) == []
    row = store_jobs.get_job(stopped)
    assert (row["status"], row["error_code"]) == ("failed", "interrupted")
    assert not _slot_held(stopped)

    blocking_codex.unlink()
    issued, both = _start_blocked_job(blocking_codex, "cj-stop-cancel")
    assert _cancel(both, issued["key"]).json()["status"] == "cancelled"
    codex_jobs_worker.stop_dispatch()
    assert codex_jobs_worker.wait_jobs(time.monotonic() + 15) == []
    assert store_jobs.get_job(both)["status"] == "cancelled"
    assert not _slot_held(both)


class _FirstStartFails:
    """最初の 1 回だけスレッドを起こせない `threading`（外部の境界＝OS のスレッドの起動の失敗）。"""
    Event = threading.Event
    failed: list = []

    class Thread(threading.Thread):
        def start(self):
            if not _FirstStartFails.failed:
                _FirstStartFails.failed.append(self.name)
                raise RuntimeError("can't start new thread")
            super().start()


@pytest.mark.slow
def test_jobs_claimed_in_a_cycle_whose_first_thread_fails_to_start_all_end_and_free_their_slots(fake_codex, monkeypatch):
    """取り出した回の最初のスレッドの起動が失敗しても、取り出したジョブはどれも終わりの状態になり、枠を返し、手元の登録も残らない。"""
    issued = _keyed("cj-thread-fail", with_destination=False)
    job_ids = [_submit_job(issued["key"], f"起動の失敗{i}") for i in range(2)]
    monkeypatch.setattr(_FirstStartFails, "failed", [])
    monkeypatch.setattr(codex_jobs_worker, "threading", _FirstStartFails)
    monkeypatch.setattr(codex_jobs_worker, "_watcher", None)
    for _ in range(2):   # 取り出しのループと同じく、1 回の例外は次の回へ持ち越さない
        try:
            codex_jobs_worker.dispatch_cycle()
        except Exception:
            pass
    assert _FirstStartFails.failed, "起動の失敗を注入できていない"

    def _settled(job_id: str) -> bool:
        return (store_jobs.get_job(job_id)["status"] not in ("queued", "running")
                and not _slot_held(job_id) and job_id not in codex_jobs_worker._running)
    assert _until(lambda: all(_settled(j) for j in job_ids)), \
        {j: (store_jobs.get_job(j)["status"], _slot_held(j), j in codex_jobs_worker._running) for j in job_ids}


def test_submit_is_503_and_capability_unavailable_without_a_live_answer_worker(fake_codex, monkeypatch):
    """同じ版の生きている回答のワーカーが居なければ、ジョブの受付は 503 で行を作らず、`capabilities` は使えない（`backend_unreachable`）。"""
    issued = _keyed("cj-noworker", with_destination=False)
    monkeypatch.setattr(app_version, "current", lambda: "test-no-answer-worker")
    r = _submit({"world": "v1", "query": "ワーカーなし", "scope_all": True}, api_key=issued["key"])
    assert r.status_code == 503, r.text
    assert "Codex が今実行できません" in r.json()["detail"]
    with store._connect() as c:
        assert c.execute("SELECT count(*) AS n FROM codex_jobs WHERE key_id=%s", (issued["id"],)).fetchone()["n"] == 0
    assert codex_jobs_worker.capability() == (True, False, "backend_unreachable")
