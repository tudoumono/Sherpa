"""別のブラウザから管理者の動作確認を追跡し、送信の重複と途中結果の消失を防ぐ。"""
import json
import threading

import pytest

from fastapi.testclient import TestClient

from sherpa import connectivity, ops_background, ops_checks, ops_resources, store
from sherpa.api import app
from sherpa.routers.extras import ai_registry

_STATUS = "/admin/ops/background"
_CHECKS = "/admin/ops/checks?background=true"
_MODEL = "/admin/ai/use?background=true"


def _wait(lock):
    assert lock.acquire(timeout=5)
    lock.release()


def _choice():
    return {"connection": "cloud", "model": "example-chat", "purpose": "check", "approved": True,
            "draft": {"name": "example-chat", "chat": True, "description": "not-for-history"},
            "revision": ai_registry._revision(store.get_system_settings())}


def test_model_returns_before_completion_and_persists_each_item(auth_disabled, monkeypatch):
    entered = threading.Event()
    resume = threading.Event()
    calls = []

    def probe(paid, *, path, ids, settings, run_settings):
        calls.append((path, ids, paid))
        if ids == ["sample_tools"]:
            entered.set()
            assert resume.wait(timeout=5)
        return [{"id": ids[0], "status": "ok", "host": "https://example.invalid/private"}]

    monkeypatch.setattr(connectivity, "run_checks", probe)
    admin = TestClient(app)
    choice = _choice()
    assert admin.post(_MODEL, json={**choice, "approved": False}).status_code == 422
    assert admin.post(_MODEL, json={**choice, "revision": "old"}).status_code == 409
    assert admin.post(_MODEL, json={**choice, "purpose": "ops"}).status_code == 422
    try:
        accepted = admin.post(_MODEL, json=choice)
        assert accepted.status_code == 202
        run_id = accepted.json()["run_id"]
        admin.close()
        assert entered.wait(timeout=5)
        other = TestClient(app)
        response = other.get(_STATUS)
        assert response.headers["cache-control"] == "no-store"
        run = response.json()["model"]
        assert run["run_id"] == run_id and run["state"] == "running" and run["total"] == 2
        assert run["model"] == choice["model"] and run["current"]
        assert [r["id"] for r in run["results"]] == ["codex.codex"]
        interrupted = ops_background._restore("model")
        assert interrupted["state"] == "interrupted" and interrupted["results"] == run["results"]
        assert other.post(_CHECKS, json={"ids": ["api.embed"]}).status_code == 409
        assert other.post("/admin/ops/checks", json={"ids": ["api.embed"]}).status_code == 409
    finally:
        resume.set()
        _wait(ops_checks.running)
    assert calls == [("codex", ["codex"], True), ("codex", ["sample_tools"], True)]
    result = other.get(_STATUS).json()["model"]
    assert result["state"] == "completed" and len(result["results"]) == 2
    assert ops_background._restore("model") == result
    assert choice["revision"] == _choice()["revision"]
    assert store.list_audit(action="admin.model.check", limit=1)[0]["detail"] == {"run_id": run_id, "status": "ok"}
    records = json.dumps([r["detail"] for r in store.list_audit(resource_id=run_id)])
    assert "not-for-history" not in records and "/private" not in records


@pytest.mark.parametrize("kind", ["system", "model"])
def test_cancel_stops_before_next_check_and_keeps_results(auth_disabled, monkeypatch, kind):
    entered = threading.Event()
    resume = threading.Event()
    calls = []

    def probe(paid, *, ids, **kwargs):
        calls.extend(ids)
        entered.set()
        assert resume.wait(timeout=5)
        return [{"id": ids[0], "status": "ng"}]

    monkeypatch.setattr(connectivity, "run_checks", probe)
    admin = TestClient(app)
    assert admin.post(_CHECKS, json={"ids": ["unknown"]}).status_code == 422
    try:
        if kind == "model":
            accepted = admin.post(_MODEL, json=_choice())
        else:
            accepted = admin.post(_CHECKS, json={"ids": ["api.postgres", "api.elasticsearch"]})
        assert accepted.status_code == 202
        assert entered.wait(timeout=5)
        run_id = accepted.json()["run_id"]
        assert admin.post(_STATUS + "/other/cancel").status_code == 409
        cancel = _STATUS + "/" + run_id + "/cancel"
        assert admin.post(cancel).json()["state"] == "cancelling"
    finally:
        resume.set()
        _wait(ops_checks.running)
    run = admin.get(_STATUS).json()[kind]
    if kind == "model":
        assert store.list_audit(action="admin.model.check", limit=1)[0]["detail"] == {
            "run_id": run_id, "status": "ng", "failed_ids": ["codex.codex"], "causes": {"codex.codex": "unknown"}}
    assert run["state"] == "cancelled" and len(calls) == len(run["results"]) == 1
    assert ops_checks.history(run_id)[0]["results"] == run["results"]
    assert admin.post(cancel).status_code == 409


def test_disk_start_is_exclusive_and_recovers_completed_sections(auth_disabled, monkeypatch, tmp_path):
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setenv("SHERPA_OBSERVATION_DIR", str(tmp_path / "observations"))
    monkeypatch.setenv("RUN_DIR", str(tmp_path / "run"))
    (tmp_path / "derived").mkdir()
    (tmp_path / "derived" / "sample").write_bytes(b"123")
    workers = [{"state": "running"}]
    monkeypatch.setattr(ops_resources.worker_status.store_workers, "list_live", lambda role: workers)
    admin = TestClient(app)
    path = "/admin/ops/disk"
    assert admin.post(path).status_code == 409
    workers.clear()
    with ops_resources._disk_lock:
        assert admin.post(path).status_code == 409
    assert admin.post(path).status_code == 202
    _wait(ops_resources._disk_lock)
    run = admin.get(_STATUS).json()["disk"]
    assert run["state"] == "completed" and len(run["results"]) == run["total"] == 3
    assert run["results"][0]["bytes"] == 3 and run["results"][1]["bytes"] is None
    assert ops_background._restore("disk") == run


def test_web_shutdown_keeps_completed_items_and_never_starts_the_next_check(auth_disabled, monkeypatch):
    from sherpa import ops_stop

    entered = threading.Event()
    resume = threading.Event()
    calls = []

    def probe(paid, *, ids, **kwargs):
        calls.extend(ids)
        if ids == ["elasticsearch"]:
            entered.set()
            assert resume.wait(timeout=5)
        return [{"id": ids[0], "status": "ok"}]

    monkeypatch.setattr(connectivity, "run_checks", probe)
    admin = TestClient(app)
    accepted = admin.post(_CHECKS, json={"ids": ["api.postgres", "api.elasticsearch", "api.neo4j"]})
    assert accepted.status_code == 202
    try:
        assert entered.wait(timeout=5)
        ops_stop.shutdown(timeout=0)
    finally:
        resume.set()
        _wait(ops_checks.running)
    run = admin.get(_STATUS).json()["system"]
    assert run["state"] == "interrupted" and run["finished_at"]
    assert [r["id"] for r in run["results"]] == ["api.postgres"]
    assert calls == ["postgres", "elasticsearch"]
    assert ops_background._restore("system") == run
    assert ops_checks.history(run["run_id"])[0]["state"] == "interrupted"


def test_single_tool_check_keeps_target_on_return(auth_disabled, monkeypatch):
    from sherpa.providers.codex import tool_checks

    monkeypatch.setattr(tool_checks, "_check", lambda row, cli: ("ok", None))
    admin = TestClient(app)
    response = admin.post(_CHECKS, json={"ids": ["tools.mmdc"], "include_paid": False})
    assert response.status_code == 202
    assert response.json()["tool_id"] == "tools.mmdc"
    _wait(ops_checks.running)
    result = admin.get(_STATUS).json()["system"]
    assert result["state"] == "completed" and result["tool_id"] == "tools.mmdc"
    assert [row["id"] for row in result["results"]] == ["tools.mmdc"]
    assert ops_background._restore("system") == result
