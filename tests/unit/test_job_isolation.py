"""外部調査の実行枠、受付時の疎通判定、運用調査の時間制限。"""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from sherpa import codex_jobs_worker as worker, health, ops_assistant, store
from sherpa.mcp_http import endpoint
from sherpa.store import codex_jobs as jobs


@pytest.mark.parametrize("limit,chats,external,expected", [
    (1, 0, 0, 1), (1, 1, 0, 0), (1, 0, 1, 0), (4, 0, 0, 3),
    (4, 0, 3, 0), (4, 1, 2, 1), (4, 2, 2, 0), (2, 0, 3, 0),
])
def test_external_slot_limit(monkeypatch, limit, chats, external, expected):
    inserted = []

    def execute(sql, args=None):
        if "pg_advisory_xact_lock" in sql:
            return
        if "count(*)" in sql:
            n = external + (chats if "chat_turn_runs" in sql else 0)
            return SimpleNamespace(fetchone=lambda: {"n": n})
        if sql == jobs._CLAIM_SQL:
            return SimpleNamespace(fetchall=lambda: [{"id": i} for i in range(args[1])])
        assert "INSERT INTO codex_job_slots" in sql
        inserted.append(args[0])

    monkeypatch.setattr(jobs, "_ensure", lambda: None)
    monkeypatch.setattr(jobs.chat_runs, "_ensure_table", lambda: None)
    monkeypatch.setattr(jobs, "_connect", lambda: nullcontext(SimpleNamespace(execute=execute)))
    claimed = jobs.claim_queued_jobs_within(limit, owner="worker")
    assert len(claimed) == len(inserted) == expected


def test_mcp_is_required_at_submission_and_recovers(monkeypatch):
    import shutil

    monkeypatch.setattr(worker, "_answer_worker_alive", lambda: True)
    monkeypatch.setattr(store, "_read_system_settings_fresh", lambda: {})
    monkeypatch.setattr(store, "get_system_run_settings", lambda: {})
    monkeypatch.setattr(worker, "get_provider", lambda *a, **kw: worker.CodexProvider(system_settings={}))
    monkeypatch.setattr(shutil, "which", lambda _: "available")
    monkeypatch.setattr(health, "_ai_check_codex", lambda *a: None)
    for state in (endpoint.DOWN, endpoint.OTHER):
        monkeypatch.setattr(endpoint, "probe", lambda *a: state)
        with pytest.raises(worker.McpUnavailable):
            worker.check_available()
        assert worker.capability() == (True, False, "backend_unreachable")
    monkeypatch.setattr(endpoint, "probe", lambda *a: endpoint.WINDOW)
    worker.check_available()
    assert worker.capability() == (True, True, None)


def test_default_job_rechecks_owner_before_launch(monkeypatch):
    monkeypatch.setattr(store, "_read_system_settings_fresh", lambda: {"user_api_keys_allowed": False})
    monkeypatch.setattr(jobs, "key_principal", lambda _: {"owner_uid": "user"})
    with pytest.raises(worker.job_methods.MethodUnavailable):
        worker._authorized_provider({"id": "demo", "world": "example"})


def test_assistant_expiry_stops_further_reads_and_next_request_recovers(monkeypatch):
    clock = [0]
    calls = []
    monkeypatch.setattr(ops_assistant, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(ops_assistant, "ask", lambda *a: {"reads": [{"read": "tools"}, {"read": "server"}]})

    def read(spec):
        calls.append(spec["read"])
        clock[0] += ops_assistant.INVESTIGATION_SECONDS

    with pytest.raises(HTTPException) as error:
        ops_assistant.investigate({}, "target", "question", [], [], read)
    assert error.value.status_code == 504 and calls == ["tools"]
    monkeypatch.setattr(ops_assistant, "ask", lambda *a: {"answer": "確認しました"})
    assert ops_assistant.investigate({}, "target", "question", [], [], read) == ("確認しました", [])
