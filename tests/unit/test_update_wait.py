"""更新待機中の受付と終了時の自動解除。"""
import json
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from sherpa import store, update_wait as wait
from sherpa.store import chat_runs, codex_jobs


def test_update_notice_only_before_pending_restart(tmp_path):
    path = tmp_path / "upgrade-schedule.json"
    when = 1800000000
    assert wait._scheduled_notice(path, when - 1) == {}
    for invalid in (b"{", b"[]", b"\xff"):
        path.write_bytes(invalid)
        assert wait._scheduled_notice(path, when - 1) == {}
    schedule = {"state": "pending", "when": when, "restart": True, "path": "private"}
    path.write_text(json.dumps(schedule))
    for now in (when - 901, when, when + 1):
        assert wait._scheduled_notice(path, now) == {}
    for now in (when - 900, when - 1):
        assert wait._scheduled_notice(path, now) == {"scheduled_time": datetime.fromtimestamp(when).strftime("%H:%M")}
    for change in ({"state": "cancelled"}, {"restart": False}, {"restart": "true"}, {"when": str(when)}):
        path.write_text(json.dumps(schedule | change))
        assert wait._scheduled_notice(path, when - 1) == {}


def test_drain_admission_and_resume():
    store.init_schema()
    turn = uuid4().hex
    def reserve():
        return chat_runs.reserve_turn(turn_id=turn, user_id="sample", started_at=datetime.now(timezone.utc),
                                      conversation_id=None, scope_paths=[], max_per_user=100, max_global=100)
    assert reserve() is None
    try:
        with wait.synchronous_work(), wait.synchronous_work(publication="demo"):
            with store._connect(autocommit=True, application_name="slouch-restart") as c:
                c.execute("SELECT pg_advisory_lock(%s,%s)", (wait._NS, wait._GATE))
                assert wait.status(False) == {"waiting": True}
                state = wait.status(True)
                assert state["maintenance"] >= 1
                assert state["chat"] >= 1 and state["external"] >= 1 and state["action"] == "restart"
                with pytest.raises(wait.UpdateWaiting):
                    reserve()
                with pytest.raises(wait.UpdateWaiting):
                    store.enqueue_ingest_run("sample", "refresh", {}, "fresh", "1")
                with pytest.raises(wait.UpdateWaiting):
                    codex_jobs.insert_job(job_id="example", key_id=1, world="sample", query="sample",
                                          scope_paths=[], depth="normal")
                with pytest.raises(wait.UpdateWaiting), wait.synchronous_work():
                    pytest.fail("conversion accepted")
                chat_runs.cancel_reservation(turn)
                assert wait.status(True)["chat"] == state["chat"] - 1
        assert wait.status(False) == {"waiting": False}
        wait.ensure_accepting()
    finally:
        chat_runs.cancel_reservation(turn)


def test_cancellation_does_not_stop_services(monkeypatch):
    store.init_schema()
    def cancel(_):
        raise KeyboardInterrupt
    monkeypatch.setattr(wait.time, "sleep", cancel)
    monkeypatch.setattr(wait.subprocess, "call", lambda *a, **kw: pytest.fail("stopped"))
    with wait.synchronous_work():
        assert wait.main() == 130
    wait.ensure_accepting()


def _total(c):
    return sum(wait.counts(c).values())


def test_publication_and_its_extraction_count_once_through_switch():
    store.init_schema()
    world = "sample-" + uuid4().hex
    with store._connect(autocommit=True) as c:
        baseline = _total(c)
        with wait.synchronous_work(publication=world):
            run = store.start_ingest_run(world)
            try:
                assert _total(c) == baseline + 1
            finally:
                store.finish_ingest_run(run["id"], status="failed")
            assert _total(c) == baseline + 1
        assert _total(c) == baseline


@pytest.mark.parametrize("op, waited", [("refresh", False), ("register", False), ("delete", False),
                                        ("rebind", True), ("reconvert", True), ("rag_regenerate_rules", True)])
def test_only_unresumable_ingest_is_waited_and_queue_is_left_for_next_start(op, waited):
    store.init_schema()
    version = uuid4().hex
    run = held = None
    with store._connect(autocommit=True) as c:
        before, later = wait.counts(c)["ingest"], wait.deferred(c)
        try:
            _, run = store.enqueue_ingest_run("sample-" + version, op, {"rel": "sample.txt"}, "fresh", version)
            assert wait.counts(c)["ingest"] == before
            assert wait.deferred(c)["queued"] == later["queued"] + 1
            held = store.claim_queued_run("sample-worker", version)
            assert held.run["id"] == run["id"]
            assert wait.counts(c)["ingest"] == before + waited
            assert wait.deferred(c)["resuming"] == later["resuming"] + (not waited)
            held.close()   # ワーカーが突然消えた回は進まないので、待ち続けない
            assert wait.counts(c)["ingest"] == before
        finally:
            if held:
                held.close()
            if run:
                c.execute("DELETE FROM ingest_replacements WHERE world=%s", ("sample-" + version,))
                c.execute("DELETE FROM ingest_runs WHERE id=%s", (run["id"],))


def test_worker_leaves_queue_untouched_while_waiting_and_continues_after_cancel():
    store.init_schema()
    version = uuid4().hex
    _, run = store.enqueue_ingest_run("sample-" + version, "refresh", {}, "fresh", version)
    held = None
    try:
        with store._connect(autocommit=True, application_name="slouch-restart") as c:
            c.execute("SELECT pg_advisory_lock(%s,%s)", (wait._NS, wait._GATE))
            assert store.claim_queued_run("sample-worker", version) is None
            assert store.count_queued_runs(version)[0] == 1
        held = store.claim_queued_run("sample-worker", version)
        assert held.run["id"] == run["id"]
    finally:
        if held:
            held.close()
        with store._connect(autocommit=True) as c:
            c.execute("DELETE FROM ingest_replacements WHERE world=%s", ("sample-" + version,))
            c.execute("DELETE FROM ingest_runs WHERE id=%s", (run["id"],))


@pytest.mark.parametrize("kind", ["graph", "recheck"])
def test_background_maintenance_is_counted_from_acceptance_to_the_end(kind, monkeypatch):
    from contextlib import contextmanager

    from fastapi import BackgroundTasks

    from sherpa.ingest import graph_rebuild
    from sherpa.publication import recheck
    store.init_schema()
    world = "sample-" + uuid4().hex
    seen = []

    def maintenance():
        with store._connect(autocommit=True) as c:
            return wait.counts(c)["maintenance"]

    @contextmanager
    def locked(*args, **kwargs):
        seen.append(maintenance())
        raise recheck.Blocked("処理まで進みました。")
        yield

    def process(*args):
        seen.append(maintenance())
        return {"status": "failed", "message": "処理まで進みました。"}

    monkeypatch.setattr(graph_rebuild, "_process", process)
    monkeypatch.setattr(recheck.state, "locked", locked)
    monkeypatch.setattr(recheck, "current_context", lambda *args: {"token": "token"})
    module = graph_rebuild if kind == "graph" else recheck

    def start(tasks):
        if kind == "graph":
            return graph_rebuild.start(world, "sample", tasks)
        return recheck.start(world, "sample", "token", tasks)

    baseline = maintenance()
    tasks = BackgroundTasks()
    assert start(tasks)["status"] == "queued"
    assert maintenance() == baseline + 1
    with store._connect(autocommit=True, application_name="slouch-stop") as c:
        c.execute("SELECT pg_advisory_lock(%s,%s)", (wait._NS, wait._GATE))   # 受付の後、処理が始まる前に待機を始める
        with pytest.raises(wait.UpdateWaiting):
            start(BackgroundTasks())
        task, = tasks.tasks
        task.func(*task.args, **task.kwargs)
    assert seen == [baseline + 1]
    assert module._results[world][1]["message"] == "処理まで進みました。"
    assert maintenance() == baseline


@pytest.mark.parametrize("cancel", [False, True])
def test_worker_of_the_previous_version_cannot_pick_the_queue_while_stopping(cancel, monkeypatch):
    store.init_schema()
    version = uuid4().hex
    _, run = store.enqueue_ingest_run("sample-" + version, "rebind", {}, "fresh", version)
    seen = []

    def old_claim():
        with monkeypatch.context() as m:
            m.setattr(wait, "accepting", lambda c: True)   # 0.20.22 のワーカーは待機中かを確かめない
            return store.claim_queued_run("sample-worker", version)

    def stop(*args, **kwargs):
        seen.append(old_claim())
        if cancel:
            raise KeyboardInterrupt
        with store._connect(autocommit=True) as c:         # 停止処理は PostgreSQL も止める
            c.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name LIKE 'slouch-%%' "
                      "AND datname=current_database()")
        return 0

    monkeypatch.setattr(wait.subprocess, "call", stop)
    monkeypatch.setattr(wait.time, "sleep", lambda _: pytest.fail("順番待ちを待っている"))
    held = None
    try:
        assert wait.main() == (130 if cancel else 0)
        assert seen == [None]
        held = old_claim()
        assert held.run["id"] == run["id"]
    finally:
        for claimed in (*seen, held):
            if claimed:
                claimed.close()
        with store._connect(autocommit=True) as c:
            c.execute("DELETE FROM ingest_replacements WHERE world=%s", ("sample-" + version,))
            c.execute("DELETE FROM ingest_runs WHERE id=%s", (run["id"],))


@pytest.mark.parametrize("value, lines", [
    (None, ["再起動後に続ける取り込み 3件（順番待ち 2件）"]),
    ("0", ["再起動後に続ける取り込み 2件（順番待ち 2件）",
           "中断する取り込み 1件は自動では再開しません。再起動後に「登録フォルダ」の「資料を取り込む」を押してください。"]),
])
def test_interrupted_ingest_is_not_promised_when_auto_resume_is_off(value, lines, monkeypatch):
    monkeypatch.delenv("SHERPA_RESUME_INTERRUPTED", raising=False)
    if value:
        monkeypatch.setenv("SHERPA_RESUME_INTERRUPTED", value)
    assert wait._carried({"resuming": 1, "queued": 2}, "再起動後") == lines


@pytest.mark.parametrize("value, auto", [("1", True), ("0", False)])
@pytest.mark.parametrize("action", ["restart", "stop"])
def test_status_follows_the_setting_read_by_the_stopping_side(action, value, auto, monkeypatch):
    store.init_schema()
    monkeypatch.setenv("SHERPA_RESUME_INTERRUPTED", value)
    name = wait._waiter_name(action)
    monkeypatch.setenv("SHERPA_RESUME_INTERRUPTED", "0" if auto else "1")   # Web は起動時の古い値のまま
    with store._connect(autocommit=True, application_name=name) as c:
        c.execute("SELECT pg_advisory_lock(%s,%s)", (wait._NS, wait._GATE))
        state = wait.status(True)
    assert (state["action"], state["auto_resume"]) == (action, auto)
