from __future__ import annotations

import pytest

from sherpa import ops_checks, ops_resources


def test_individual_check_never_runs_other_ingest_writes(tmp_path, monkeypatch):
    from sherpa import store
    from sherpa.ingest import connectivity_relay

    monkeypatch.setenv("SHERPA_INGEST_STATE_FILE", str(tmp_path / "worker"))
    monkeypatch.setattr(store, "get_system_settings", lambda **kw: {})
    rid = connectivity_relay.write_request(False, ids=["postgres"])
    monkeypatch.setattr("psycopg.connect", lambda *a, **kw: (_ for _ in ()).throw(ConnectionError()))
    relay = connectivity_relay.Relay()
    relay.poll()
    relay.wait()
    rows = connectivity_relay.read_result(rid)
    assert [(r["id"], r["status"]) for r in rows] == [("postgres", "ng")]


def test_unknown_check_id_is_rejected_before_any_execution():
    with pytest.raises(ValueError):
        ops_checks.run_checks(["api.postgres", "api.unknown"], False, "admin")


def test_ocr_probes_excluded_from_assistant_and_model_checks():
    items = ops_checks.select_items(["ocr.image", "ocr.pdf"])
    assert all(item["path"] == "ocr" and item["temporary_write"] and not item["may_charge"] for item in items)
    assert not ops_checks.investigation_checks(items)
    for item in items:
        with pytest.raises(ValueError):
            ops_checks.validate_model_ids([item["id"]])
    assert ops_checks.select_items(["worker.ocr"])[0]["path"] == "worker"


def test_ocr_idle_unloaded_and_disabled_are_not_failures():
    assert ops_resources.ocr_state(False, {})[0] == "skipped"
    assert ops_resources.ocr_state(True, {"available": True, "workers": [
        {"available": True, "model_hashes_valid": True, "status": "idle"},
    ]})[0] == "ok"
    assert ops_resources.ocr_state(True, {"available": False, "unavailable_reason": "schema_not_ready"})[0] == "incomplete"


def test_missing_proc_is_not_zero_usage(tmp_path):
    data = ops_resources.measure(tmp_path, tmp_path)
    assert data["server"]["memory_used"] is None
    assert data["app"]["cpu_pct"] is None


def test_ops_reject_regular_users_before_reading_diagnostics(monkeypatch):
    from fastapi.testclient import TestClient

    from sherpa import store
    from sherpa.api import app

    monkeypatch.delenv("SHERPA_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("SHERPA_AUTH_MODE", raising=False)
    monkeypatch.setattr(store, "session_user", lambda token: {"uid": "reader", "role": "user"})
    client = TestClient(app)
    client.cookies.set("sherpa_session", "sample")
    for path in ("checks", "disk", "resources"):
        assert client.get("/admin/ops/" + path).status_code == 403
    assert client.post("/admin/ops/checks", json={"ids": ["api.embed"]}).status_code == 403


def test_shared_check_result_is_recorded_once_without_credentials(monkeypatch):
    import json

    from sherpa import store

    records = []
    monkeypatch.setattr(store, "audit", lambda *args, **kw: records.append(kw["detail"]))
    result = ops_checks.run_model_checks(["api.embed", "api.embed"], {
        "openai_api_key": "sample_secret_value", "embed_provider": "auto", "cloud_provider": "openai",
    }, False, "admin")
    assert len(result["results"]) == 1
    assert result["results"][0]["status"] == "skipped"
    assert records[-1]["run_id"] == records[0]["run_id"]
    assert "sample_secret_value" not in json.dumps(records)


@pytest.mark.parametrize("kind", ["tool", "es"])
def test_noninteractive_probe_approves_only_sample_tools(tmp_path, kind):
    import tomllib

    from sherpa import ops_probes

    config = tmp_path / "config.toml"
    config.write_text('approval_policy = "never"\n')
    ops_probes.prepare(kind, tmp_path, tmp_path, [])
    settings = tomllib.loads(config.read_text())
    assert settings["approval_policy"] == "never"
    assert "default_tools_approval_mode" not in settings
    assert settings["mcp_servers"]["sample"]["default_tools_approval_mode"] == "approve"


def test_degradation_requires_failure_then_verified_answer(tmp_path):
    import json
    import subprocess
    import sys

    from sherpa import ops_probe_tool

    receipt = tmp_path / "expected"
    argv = [sys.executable, "-I", ops_probe_tool.__file__, str(receipt), "es"]
    def calls(names):
        return "".join(json.dumps({"id": i, "method": "tools/call", "params": {
            "name": name, "arguments": {"number": 7}}}) + "\n" for i, name in enumerate(names))

    subprocess.run(argv, input=calls(["read_sample"]), capture_output=True, text=True, check=True, timeout=5)
    assert not receipt.exists()
    proc = subprocess.run(argv, input=calls(["search_sample", "read_sample"]),
                          capture_output=True, text=True, check=True, timeout=5)
    failed, answer = [json.loads(x)["result"] for x in proc.stdout.splitlines()]
    assert failed["isError"]
    assert answer["content"][0]["text"] == receipt.read_text()


@pytest.mark.usefixtures("real_mcp_window")
def test_selected_codex_tools_needs_production_mcp(monkeypatch, tmp_path):
    import socket

    from sherpa import connectivity, llm, store

    monkeypatch.setenv("RUN_DIR", str(tmp_path / "run"))
    monkeypatch.setattr("shutil.which", lambda name, *a, **kw: "/usr/bin/codex" if name == "codex" else None)
    monkeypatch.setattr(llm, "assert_openai_io_allowed", lambda: None)
    monkeypatch.setattr(store, "get_system_settings", lambda **kw: {})
    monkeypatch.setattr(store, "list_worlds_db", list)
    monkeypatch.setattr(store, "get_system_run_settings", lambda: {"codex_model_provider": "openai"})
    monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: pytest.fail("MCP が停止中に Codex を起動した"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        monkeypatch.setenv("SHERPA_MCP_HTTP_PORT", str(sock.getsockname()[1]))
    rows = connectivity.run_checks(True, path="codex", ids=["codex_tools"],
                                   settings={"cloud_provider": "openai", "openai_api_key": "sample"})
    assert rows[0]["status"] == "ng" and rows[0]["reason"] == "道具のサーバーが動いていない"
    assert "codex.sample_tools" in {item["id"] for item in ops_checks.catalog()}


def test_ops_history_identifies_safe_endpoint_and_changed_configuration(monkeypatch):
    import json
    import urllib.error

    from fastapi.testclient import TestClient

    from sherpa import store
    from sherpa.api import app

    settings = {"ollama_url": "http://localhost:11434"}
    records = []
    monkeypatch.setattr(store, "session_user", lambda token: {"uid": "admin", "role": "admin"})
    monkeypatch.setattr(store, "get_system_settings", lambda **kw: dict(settings))
    monkeypatch.setattr(store, "audit", lambda *args, **kw: records.append(kw["detail"]))
    monkeypatch.setattr(store, "list_audit", lambda **kw: [{"detail": records[-1]}])
    monkeypatch.setenv("ES_URL", "http://sample:fixture-secret@localhost:9220/fixture-secret?q=fixture-secret")
    def refuse(*args, **kw):
        raise urllib.error.URLError(ConnectionRefusedError())
    monkeypatch.setattr("urllib.request.urlopen", refuse)
    client = TestClient(app)
    client.cookies.set("sherpa_session", "sample")
    result = client.post("/admin/ops/checks", json={"ids": ["api.elasticsearch"]}).json()
    assert result["results"][0]["host"] == "localhost:9220"
    assert "fixture-secret" not in json.dumps(records)
    assert client.get("/admin/ops/checks").json()["history"][0]["settings_changed"] is False
    settings["ollama_url"] = "http://localhost:11435"
    assert client.get("/admin/ops/checks").json()["history"][0]["settings_changed"] is True


def test_probe_respects_image_restriction(monkeypatch):
    from types import SimpleNamespace

    from sherpa import connectivity
    target = SimpleNamespace(sys_s={"codex_image_input": {"openai": False}},
                             provider=SimpleNamespace(_ollama_base_url=None), host=None, route=None)
    monkeypatch.setattr(connectivity, "_codex_target", lambda *a: target)
    monkeypatch.setattr(connectivity, "_codex_exec", lambda *a, **kw: pytest.fail("画像送信禁止"))
    result, = connectivity.run_checks(True, path="codex", ids=["image"])
    assert result["status"] == "skipped" and "許可" in result["reason"]


def test_model_check_never_queries_production_docs():
    with pytest.raises(ValueError):
        ops_checks.run_model_checks(["codex.codex_tools"], {}, True, "admin")


def test_embedding_timeout_invalidates_check():
    for key in ("embed_request_timeout_s", "search_embed_timeout_s", "embed_batch_size", "embed_parallel"):
        assert ops_checks._conditions({})["revision"] != ops_checks._conditions({key: 13})["revision"]


def test_history_cli_only_reads_admin_api(monkeypatch, capsys):
    import io
    import json
    import sys

    calls = []

    class Response(io.BytesIO):
        status = 200

    class Connection:
        def request(self, method, path, **kwargs):
            calls.append((method, path, kwargs["headers"]["Cookie"]))

        def getresponse(self):
            return Response(b'{"history":[{"run_id":"previous"}]}')

        def close(self):
            pass

    monkeypatch.setattr(sys, "argv", ["checks", "--port", "8000", "--history"])
    monkeypatch.setattr(ops_checks.getpass, "getpass", lambda _: "sample")
    monkeypatch.setattr(ops_checks.http.client, "HTTPConnection", lambda *a, **kw: Connection())
    assert ops_checks.main() == 0
    assert calls == [("GET", "/admin/ops/checks", "sherpa_session=sample")]
    assert json.loads(capsys.readouterr().out) == [{"run_id": "previous"}]
    sys.argv.append("worker.ocr")
    with pytest.raises(SystemExit) as error:
        ops_checks.main()
    assert error.value.code == 2 and len(calls) == 1


def test_worker_heartbeat_and_version_are_separate(monkeypatch):
    from sherpa import ops_resources

    monkeypatch.setattr(ops_resources.workers, "list_live", lambda role: [{"state": "idle", "app_version": "other"}])
    result = ops_resources.worker_check("answer")
    assert [s["status"] for s in result["stages"]] == ["ok", "ok", "ng", "skipped"]
    assert result["stages"][2]["label"] == "版の照合"


def test_history_with_legacy_result_without_conditions(monkeypatch):
    from sherpa import store

    monkeypatch.setattr(store, "get_system_settings", lambda: {})
    monkeypatch.setattr(store, "list_audit", lambda **kw: [{"resource_id": "historic", "detail": {
        "results": [{"id": "api.embed", "status": "ok"}]}}])
    run, = ops_checks.history()
    assert run["run_id"] == "historic" and run["conditions"] == {} and run["settings_changed"] is None
