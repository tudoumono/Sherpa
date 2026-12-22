"""更新待機中の受付と終了時の自動解除。"""
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from sherpa import store, update_wait as wait
from sherpa.store import chat_runs, codex_jobs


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
                assert state["ingest"] >= 1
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


def test_publication_and_its_extraction_count_once_through_switch():
    store.init_schema()
    world = "sample-" + uuid4().hex
    with store._connect(autocommit=True) as c:
        baseline = wait.counts(c)["ingest"]
        with wait.synchronous_work(publication=world):
            run = store.start_ingest_run(world)
            try:
                assert wait.counts(c)["ingest"] == baseline + 1
            finally:
                store.finish_ingest_run(run["id"], status="failed")
            assert wait.counts(c)["ingest"] == baseline + 1
        assert wait.counts(c)["ingest"] == baseline
