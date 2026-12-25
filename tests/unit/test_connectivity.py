"""つながりの確認（`POST /admin/connectivity/check`・`sherpa/connectivity.py`）。外部の境界（HTTP・DB・子プロセス）だけ差し替える。"""
from __future__ import annotations

import io
import json
import subprocess
import urllib.error
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sherpa import connectivity, connectivity_tools, embeddings, health, llm, store
from sherpa.api import app
from sherpa.ingest import worker_status
from sherpa.routers import connectivity_admin

KEY = "sk-test-SECRETKEY-0123456789"
ES_CRED_URL = "http://esuser:espass-secret@localhost:9200"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(connectivity_admin, "_current_user",
                        lambda request: {"uid": "adm", "role": "admin", "status": "active"})
    monkeypatch.setattr(store, "audit", lambda *a, **k: None)
    monkeypatch.setattr(worker_status, "live_workers", lambda: [])   # 既定は取り込みの係が動いていない
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def boundaries(monkeypatch):
    """DB・HTTP・Codex の境界。OpenAI への送信は `llm.post_json` の呼び出しとして数える。"""
    sent = []
    monkeypatch.setenv("ES_URL", ES_CRED_URL)
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    sys_s = {"cloud_provider": "openai", "openai_api_key": KEY, "embed_provider": "auto",
             "research_default_provider": "openai"}
    monkeypatch.setattr(store, "get_system_settings", lambda **k: dict(sys_s))
    monkeypatch.setattr(health, "_ping_postgres", lambda: None)
    monkeypatch.setattr(health, "_ping_neo4j", lambda: None)
    monkeypatch.setattr(llm, "assert_openai_io_allowed", lambda: None)

    def fake_urlopen(*a, **k):
        raise urllib.error.URLError(ConnectionRefusedError())
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    def fake_post_json(url, headers, body, timeout=90):
        sent.append(url)
        raise urllib.error.HTTPError(url, 401, "bad", {}, None)
    monkeypatch.setattr(llm, "post_json", fake_post_json)

    # Codex の起動（子プロセス）の境界。本物の codex は起こさない。
    codex_runs = []
    monkeypatch.setattr("shutil.which", lambda name, *a, **k: "/usr/bin/" + name if name == "codex" else None)
    monkeypatch.setattr(store, "get_system_run_settings", lambda: {"agent": "codex", "codex_model_provider": "openai"})

    monkeypatch.setattr(connectivity_tools, "run_server_checks",
                        lambda *a, **k: connectivity_tools.rows_incomplete("確かめきれなかった（偽）"))

    def fake_codex(argv, env, cwd, **k):
        codex_runs.append((argv, env))
        return 1, "401 Unauthorized " + KEY
    monkeypatch.setattr(connectivity, "_run_codex_once", fake_codex)
    return {"sent": sent, "sys": sys_s, "codex": codex_runs}


def _post(client, paid=False):
    return client.post("/admin/connectivity/check", json={"include_paid": paid})


def _codex_rows(resp) -> dict:
    return {x["id"]: x for x in {p["path"]: p for p in resp.json()["paths"]}["codex"]["results"]}


def test_non_admin_is_403(monkeypatch):
    monkeypatch.setattr(connectivity_admin, "_current_user",
                        lambda request: {"uid": "u", "role": "user", "status": "active"})
    r = TestClient(app, raise_server_exceptions=False).post(
        "/admin/connectivity/check", json={"include_paid": False})
    assert r.status_code == 403


def test_free_run_sends_nothing_to_openai(client, boundaries):
    r = _post(client, paid=False)
    assert r.status_code == 200
    api = {x["id"]: x for x in r.json()["paths"][0]["results"]}
    assert api["embed"]["status"] == "skipped" and api["embed"]["paid"] is True
    assert api["elasticsearch"]["status"] == "ng" and api["elasticsearch"]["reason"] == "接続を拒否された"
    assert boundaries["sent"] == []


def test_paid_run_sends_and_results_hide_secrets(client, boundaries):
    r = _post(client, paid=True)
    assert r.status_code == 200
    assert boundaries["sent"], "有料の確認は OpenAI へ送る"
    body = r.text
    for secret in (KEY, "espass-secret", "esuser"):
        assert secret not in body
    api = {x["id"]: x for x in r.json()["paths"][0]["results"]}
    assert api["embed"]["status"] == "ng" and "401" in api["embed"]["reason"]
    assert api["elasticsearch"]["host"] == "localhost"


def test_second_concurrent_run_is_409(client, boundaries):
    assert connectivity_admin._running.acquire(blocking=False)
    try:
        assert _post(client).status_code == 409
    finally:
        connectivity_admin._running.release()
    assert _post(client).status_code == 200


def _embed_ollama_row(monkeypatch, fake_post):
    monkeypatch.setattr(store, "get_system_settings", lambda **k: {})
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    monkeypatch.setattr(embeddings, "cfg", lambda *a, **k: {
        "provider": "ollama", "url": "http://localhost:11434", "model": "m", "dim": 8})
    monkeypatch.setattr(llm, "post_json", fake_post)
    return {x["id"]: x for x in connectivity.run_checks(True)}["embed"]


def test_embed_dimension_mismatch_is_ng(monkeypatch):
    """応答の次元が設定と違うと、実際の `embed()` を通って次元不一致が理由になる。"""
    row = _embed_ollama_row(monkeypatch, lambda url, headers, body, timeout=90: {"data": [{"embedding": [0.5] * 4}]})
    assert row["status"] == "ng" and "次元が合わない（設定 8・応答 4）" in row["reason"]
    assert row["route"] == "直接"
    assert [s["status"] for s in row["stages"]] == ["ok", "ok", "ok", "ng"]


def _embed_ollama_unmeasured_row(monkeypatch, fake_post):
    monkeypatch.setattr(store, "get_system_settings", lambda **k: {})
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    monkeypatch.setattr(embeddings, "cfg", lambda *a, **k: {
        "provider": "ollama", "url": "http://localhost:11434", "model": "m", "dim": None})
    monkeypatch.setattr(llm, "post_json", fake_post)
    return {x["id"]: x for x in connectivity.run_checks(True)}["embed"]


def test_embed_with_unmeasured_dim_still_asks_the_server_and_shows_response_dim(monkeypatch):
    sent = []

    def fake_post(url, headers, body, timeout=90):
        sent.append(url)
        return {"data": [{"embedding": [0.5] * 4}]}
    row = _embed_ollama_unmeasured_row(monkeypatch, fake_post)
    assert sent and row["status"] == "ok" and "応答 4次元" in row["note"] and "次元が合わない" not in str(row)


def test_embed_check_success_makes_the_measured_dim_usable_right_away(monkeypatch):
    key = ("http://localhost:11434", "m")
    monkeypatch.setitem(embeddings._ollama_dim_failed, key, 0.0)
    monkeypatch.delitem(embeddings._ollama_dim_cache, key, raising=False)
    row = _embed_ollama_unmeasured_row(monkeypatch, lambda url, headers, body, timeout=90: {"data": [{"embedding": [0.5] * 4}]})
    assert row["status"] == "ok"
    assert key not in embeddings._ollama_dim_failed and embeddings.ollama_embed_dim(*key, probe=False) == 4
    embeddings._ollama_dim_cache.pop(key, None)


def test_embed_with_unmeasured_dim_reports_connection_failure(monkeypatch):
    def fake_post(url, headers, body, timeout=90):
        raise urllib.error.HTTPError(url, 404, "no model", {}, None)
    row = _embed_ollama_unmeasured_row(monkeypatch, fake_post)
    assert row["status"] == "ng" and "モデルが無い（404）" in row["reason"]


def test_embed_http_401_is_auth_failure(monkeypatch):
    """HTTP 401 は認証の失敗が理由になる（再送しない）。"""
    def fake_post(url, headers, body, timeout=90):
        raise urllib.error.HTTPError(url, 401, "bad", {}, None)
    row = _embed_ollama_row(monkeypatch, fake_post)
    assert row["status"] == "ng" and "認証に失敗（401）" in row["reason"]


def test_embed_failure_log_keeps_the_error_kind_from_the_response_body(monkeypatch, caplog):
    """受け皿が無い通常の経路でも、失敗のログに応答の本文の分類が残る。"""
    payload = json.dumps({"error": {"type": "insufficient_quota", "code": "insufficient_quota"}}).encode()

    def fake_post(url, headers, body, timeout=90):
        raise urllib.error.HTTPError(url, 400, "bad", {}, io.BytesIO(payload))
    monkeypatch.setattr(llm, "post_json", fake_post)
    with caplog.at_level("WARNING", logger=embeddings._log.name):
        assert embeddings.embed(["a"], {"provider": "ollama", "url": "http://localhost:11434", "model": "m", "dim": 8}) is None
    assert "error_type=insufficient_quota error_code=insufficient_quota" in caplog.text


def test_route_matches_urllib_for_no_proxy_with_port(monkeypatch):
    """`NO_PROXY` にポート付きで書いた宛先は、urllib と同じく直接と判定する。"""
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("NO_PROXY", "api.example:8443")
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    assert connectivity.route_for("https://api.example:8443/v1") == "直接"
    assert connectivity.route_for("https://api.example:9443/v1") == "プロキシ経由"
    # 資格情報付きの URL は、urllib が資格情報ごと例外に照らす（当たらずプロキシへ行く）のと同じに判定する
    assert connectivity.route_for("https://user:pw@api.example:8443/v1") == "プロキシ経由"


def test_embed_accepts_array_vectors(monkeypatch):
    """埋め込みの戻りが `array('f')`（base64 の応答を戻した形）でも、次元が合えば ok。"""
    from array import array
    monkeypatch.setattr(store, "get_system_settings", lambda **k: {})
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    monkeypatch.setattr(embeddings, "cfg", lambda *a, **k: {
        "provider": "ollama", "url": "http://localhost:11434", "model": "m", "dim": 4})
    monkeypatch.setattr(embeddings, "embed", lambda texts, c, **k: [array("f", [0.5, 0.5, 0.5, 0.5])])
    assert {x["id"]: x for x in connectivity.run_checks(False)}["embed"]["status"] == "ok"


def test_response_has_four_paths_and_free_run_sends_nothing_from_codex(client, boundaries):
    """経路は 4 つ。無料の実行では OpenAI 系の Codex を起動しない（有料の印だけ出す）。"""
    r = _post(client, paid=False)
    paths = {p["path"]: p for p in r.json()["paths"]}
    assert list(paths) == ["api", "mcp", "ingest", "codex"]
    assert paths["ingest"]["label"] == "取り込みの係"
    assert [x["id"] for x in paths["codex"]["results"]] == ["codex", "codex_tools"]
    assert all(x["status"] == "skipped" and x["paid"] is True for x in paths["codex"]["results"])
    assert boundaries["codex"] == [] and boundaries["sent"] == []
    assert {x["id"] for x in paths["ingest"]["results"]} == {
        "postgres", "elasticsearch", "neo4j", "embed",
        "store_roundtrip_es", "store_roundtrip_vector", "store_roundtrip_graph"}
    assert all(x["status"] == "incomplete" and "動いていない" in x["reason"] for x in paths["ingest"]["results"])


def test_paid_codex_failure_reason_is_fixed_wording_without_output(client, boundaries):
    """Codex の出力（鍵を含む）は判定にだけ使い、結果には決まった言葉だけを出す。起動した子の env に DB・ES の資格情報は無い。"""
    r = _post(client, paid=True)
    codex = _codex_rows(r)["codex"]
    assert codex["status"] == "ng" and codex["reason"] == "認証に失敗（401）" and codex["paid"] is True
    assert KEY not in r.text and "espass-secret" not in r.text
    argv, env = boundaries["codex"][0]
    assert argv[:3] == ["codex", "exec", "--json"] and argv[-1] == "-" and "--ephemeral" in argv
    assert "ES_URL" not in env and "OPENAI_API_KEY" not in env


def test_codex_timeout_and_ollama_is_free(client, boundaries, monkeypatch):
    """Ollama で動かす Codex は無料で流す。上限を超えたら「時間切れ」。"""
    from sherpa import keys
    monkeypatch.setattr(store, "get_system_run_settings", lambda: {"agent": "codex", "codex_model_provider": "ollama"})
    monkeypatch.setattr(connectivity, "_run_codex_once", lambda argv, env, cwd: (None, ""))
    from sherpa.providers import _select_provider  # noqa: F401
    monkeypatch.setattr(keys, "resolve_ollama_url", lambda *a, **k: "http://localhost:11434")
    monkeypatch.setattr(llm, "assert_ollama_url_allowed", lambda *a, **k: None)
    from sherpa import model_catalog
    monkeypatch.setattr(model_catalog, "resolve_model", lambda *a, **k: "gpt-oss:20b")
    codex = _codex_rows(_post(client, paid=False))["codex"]
    assert codex["paid"] is False and codex["status"] == "ng" and codex["reason"].startswith("時間切れ")
    assert codex["host"] == "localhost"


def test_codex_on_openai_shows_the_builtin_endpoint_host(client, boundaries):
    """OpenAI 本家で動かす Codex も、宛先（組み込みの接続先のホスト）と経路を出す。"""
    codex = _codex_rows(_post(client, paid=False))["codex"]
    assert codex["host"] == "api.openai.com" and codex["route"] in ("直接", "プロキシ経由")


@pytest.mark.parametrize("text, expect", [
    ("Error: thread/start failed: fs sandbox helper failed with status exit status: 71: sandbox-exec: execvp() of "
     "'/zz/bin/codex' failed: Operation not permitted", "サンドボックス"),
    ('{"type":"turn.failed","error":{"message":"The \'zz-model\' model is not supported when using Codex with a ZZ account."}}',
     "使えない"),
    ("bwrap: Failed RTM_NEWADDR: Operation not permitted", "つながらない"),  # 名前空間の問題で、導入先の許可の問題ではない
    ("Error: fs sandbox helper failed with status exit status: 1: bwrap: Failed RTM_NEWADDR: Operation not permitted",
     "つながらない"),
])
def test_codex_failure_reason_names_real_codex_messages(text, expect):
    """本物の Codex が出す、サンドボックスが自身を起動できない・モデルがその使い方では使えない、の文言を決まった理由に振り分ける。"""
    assert expect in connectivity._codex_failure_reason(text)


def _fake_tool_turn(monkeypatch, *, rows=(), answer=True, events=(), code=0):
    """道具ありの Codex の起動の偽物。道具のサーバーが書く呼び出しの記録（rows）と、Codex の実行イベントだけを返す。"""
    def run(argv, env, cwd, **k):
        if not k:
            return 0, ""
        calls = Path(env["CODEX_HOME"]) / "toolcalls"
        calls.mkdir(parents=True, exist_ok=True)
        with open(calls / "calls-1-1.jsonl", "w", encoding="utf-8") as f:
            for i, r in enumerate(rows, 1):
                f.write(json.dumps({"v": 1, "turn": "connectivity-check", "proc": 1, "seq": i, "call_id": f"1:{i}",
                                    "ts": 1.0 + i, "tool": "list_docs", **r}) + "\n")
        if answer:
            Path(argv[argv.index("-o") + 1]).write_text("3", encoding="utf-8")
        return code, "\n".join(json.dumps({"type": "item.completed", "item": e}) for e in events)
    monkeypatch.setattr(connectivity, "_run_codex_once", run)


def _tools_row(client):
    return _codex_rows(_post(client, paid=True))["codex_tools"]


def test_codex_tools_ok_when_the_tool_server_logged_a_successful_call(client, boundaries, monkeypatch):
    monkeypatch.setattr(store, "list_worlds_db", lambda: [{"world_id": "registered"}])
    _fake_tool_turn(monkeypatch, rows=[{"status": "ok", "count": 3}])
    row = _tools_row(client)
    assert row["status"] == "ok" and row["paid"] is True and row["reason"] is None


def test_codex_tools_sample_only_until_registration(boundaries, monkeypatch):
    from sherpa import worlds
    from sherpa.store import mcp_keys

    registered = []
    monkeypatch.setattr(store, "list_worlds_db", lambda: registered)
    monkeypatch.setattr(worlds, "discover_fs_world_ids_strict", lambda: [])
    seen = []
    issue = mcp_keys.issue_key

    def record(context, **kwargs):
        world = kwargs["world"]
        if world.startswith("mcpcheck"):
            root = Path(context["SHERPA_MCP_WORLD_ROOT"])
            assert [p.name for p in root.iterdir()] == ["sample.md"]
            seen.append((world, root))
        else:
            seen.append((world, None))
        return issue(context, **kwargs)

    monkeypatch.setattr(mcp_keys, "issue_key", record)
    row, = connectivity.run_checks(False, path="codex", ids=["codex_tools"])
    assert row["status"] == "skipped" and not seen and not boundaries["codex"]
    for result, count, status in [("ok", 1, "ok"), ("ok", 0, "ng"), ("truncated", 1, "ng")]:
        _fake_tool_turn(monkeypatch, rows=[{"status": result, "count": count}])
        row, = connectivity.run_checks(True, path="codex", ids=["codex_tools"])
        assert row["status"] == status
        assert "架空資料" in row["note" if status == "ok" else "reason"]
        assert not seen[-1][1].exists()
    assert seen[0][0] != seen[1][0]
    registered.append({"world_id": "registered"})
    _fake_tool_turn(monkeypatch, rows=[{"status": "error", "error_kind": "originals_unavailable"}])
    row, = connectivity.run_checks(True, path="codex", ids=["codex_tools"])
    assert seen[-1] == ("registered", None)
    assert row["status"] == "ng" and "originals_unavailable" in row["reason"]


def test_codex_tools_discovery_failure_does_not_use_sample(boundaries, monkeypatch):
    from sherpa import worlds

    def denied():
        raise worlds.ExternalResolverError("denied")

    monkeypatch.setattr(store, "list_worlds_db", lambda: [])
    monkeypatch.setattr(worlds, "discover_fs_world_ids_strict", denied)
    row, = connectivity.run_checks(True, path="codex", ids=["codex_tools"])
    assert row["status"] == "ng" and "資料フォルダの一覧" in row["reason"]
    assert not boundaries["codex"]


def test_codex_tools_ng_when_the_model_answered_without_calling_the_tool(client, boundaries, monkeypatch):
    """返事の文は見ない。呼び出しの記録が無ければ、返事があっても「呼ばなかった」。"""
    _fake_tool_turn(monkeypatch, rows=[], answer=True)
    row = _tools_row(client)
    assert row["status"] == "ng" and row["reason"].startswith("道具を呼ばなかった")


def test_codex_tools_ng_when_the_tool_failed_or_the_server_never_started(client, boundaries, monkeypatch):
    _fake_tool_turn(monkeypatch, rows=[{"status": "error", "error_kind": "read_failed"}])
    assert "道具がエラーを返した（read_failed）" == _tools_row(client)["reason"]
    _fake_tool_turn(monkeypatch, rows=[], events=[{"type": "mcp_tool_call", "tool": "list_docs", "status": "failed"}])
    assert "道具のサーバーを起こせなかった" in _tools_row(client)["reason"]


@pytest.mark.usefixtures("real_mcp_window")  # 窓口が動いていないときの確かめは本物の応答の確かめを通す
def test_codex_tools_goes_through_the_window_and_closes_the_key(client, boundaries, monkeypatch, tmp_path):
    """Codex に窓口を登録して鍵を渡し、作業フォルダは窓口からも書ける RUN_DIR に作る。窓口が動いていなければ Codex を起こさない。"""
    import socket
    import tomllib
    from sherpa.providers.codex import mcp_http_turn
    from sherpa.store import mcp_keys
    monkeypatch.setenv("RUN_DIR", str(tmp_path / "run"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        monkeypatch.setenv("SHERPA_MCP_HTTP_PORT", str(sock.getsockname()[1]))
    started = []
    monkeypatch.setattr(connectivity, "_run_codex_once", lambda argv, env, cwd, **k: started.append(k) or (0, ""))
    row = _tools_row(client)
    assert row["status"] == "ng" and row["reason"] == "道具のサーバーが動いていない"
    assert not [k for k in started if k]                       # 道具ありの Codex は起こしていない
    made, seen = [], {}
    monkeypatch.setattr(mcp_keys, "issue_key", lambda *a, **k: made.append("k") or "smk_test")
    monkeypatch.setattr(mcp_keys, "revoke_key", lambda key: seen.setdefault("revoked", key) and True)
    monkeypatch.setattr(mcp_http_turn, "_reachable", lambda port: True)
    monkeypatch.setattr(mcp_http_turn, "_request", lambda *a, **k: 200)

    def run(argv, env, cwd, **k):
        if k:
            cfg = tomllib.loads((Path(env["CODEX_HOME"]) / "config.toml").read_text(encoding="utf-8"))
            seen.update(cfg=cfg["mcp_servers"]["sherpa"], key=env.get(mcp_http_turn.KEY_ENV), cwd=cwd)
        return 0, ""
    monkeypatch.setattr(connectivity, "_run_codex_once", run)
    _tools_row(client)
    assert made == ["k"] and seen["key"] == "smk_test" and seen["revoked"] == "smk_test"
    assert "url" in seen["cfg"] and "command" not in seen["cfg"]
    assert str(tmp_path / "run") in str(seen["cwd"]) and not Path(seen["cwd"]).exists()


def test_codex_tools_times_out_and_leaves_no_work_folder(client, boundaries, monkeypatch):
    seen = []
    monkeypatch.setattr(connectivity, "_run_codex_once", lambda argv, env, cwd, **k: seen.append(cwd) or (None, ""))
    row = _tools_row(client)
    assert row["status"] == "ng" and row["reason"].startswith("時間切れ")
    assert seen and not Path(seen[0]).exists()


def test_codex_process_group_is_killed_when_reading_its_output_fails(monkeypatch, tmp_path):
    """Codex の出力を読む途中で例外が出ても、Codex が先に終わっていても、同じプロセスグループの子（道具のサーバー）を残さない。"""
    import os
    import sys
    import time
    pid_file = tmp_path / "child.pid"
    parent = ("import subprocess, sys; c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
              " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL);"
              f" open({str(pid_file)!r}, 'w').write(str(c.pid))")
    real_popen = subprocess.Popen

    class Broken(real_popen):
        def communicate(self, *a, **k):
            real_popen.communicate(self, *a, **k)   # 親は終わっている
            raise ValueError("boom")
    monkeypatch.setattr(connectivity.subprocess, "Popen", Broken)
    with pytest.raises(ValueError):
        connectivity._run_codex_once([sys.executable, "-c", parent], dict(os.environ), tmp_path)
    child = int(pid_file.read_text())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except OSError:
            break
        time.sleep(0.1)
    else:
        os.kill(child, 9)
        pytest.fail("同じプロセスグループの子が残っている")


@pytest.mark.parametrize("message,label,hint", [
    ("error sending request: dns error: failed to lookup address", "名前解決", "DNS"),
    ("connect: Connection refused", "接続を拒否", "ポート"),
    ("proxy authentication required", "プロキシ認証", "到達は未確認"),
    ("certificate verify failed", "TLS", "証明書"),
    ("operation timed out", "時間切れ", "処理"),
    ("unexpected status 401 Unauthorized", "認証", "キー"),
    ("unexpected status 403 Forbidden", "アクセス拒否", "アクセス権"),
    ('unexpected status 404 Not Found: {"code":"DeploymentNotFound"}', "デプロイ", "デプロイ名"),
    ("unexpected status 404 Not Found", "接続先またはモデル", "特定できません"),
    ('HTTP 404 {"code":"model_not_found"}', "モデルが見つからない", "モデル名"),
    ('HTTP 400 {"code":"unsupported_parameter"}', "使えない", "対応"),
    ("unexpected status 429 Too Many Requests", "利用制限", "要求数"),
    ("usage_limit_exceeded", "利用制限", "要求数"),
    ("HTTP/2 503 Service Unavailable", "サーバー側", "稼働状況"),
    ("tokens used 404; no response", "つながらない", "判定できません"),
])
def test_codex_model_failure_explains_evidence_without_replaying_output(boundaries, monkeypatch, message, label, hint):
    from sherpa import ops_checks

    failure = {"type": "turn.failed", "error": {"message": message + " " + KEY}}
    output = json.dumps(failure) + "\n" + "retrying: timeout"
    monkeypatch.setattr(connectivity, "_run_codex_once", lambda *a, **kw: (1, output))
    item = ops_checks.select_items(["codex.codex"])
    row, = ops_checks._run_group("codex", item, True, "admin", boundaries["sys"], None)
    assert row["status"] == "ng" and label in row["reason"] and hint in row["note"]
    assert KEY not in str(row) and not boundaries["sent"]
    assert row["stages"][-1]["status"] == "ng"
    assert "Codex の起動" in [s["label"] for s in row["stages"] if s["status"] == "ok"]
    if "DeploymentNotFound" in message:
        assert row["stages"][-1]["label"] == "デプロイの確認"
        assert row["stages"][-2]["label"] == "通信経路"


def test_http_failure_separates_access_from_unreachable(boundaries, monkeypatch):
    def denied(*args, **kwargs):
        raise urllib.error.HTTPError(ES_CRED_URL, 403, KEY, {}, None)

    refused, = connectivity.run_checks(ids=["elasticsearch"])
    assert [s["status"] for s in refused["stages"]] == ["ng", "skipped"]
    monkeypatch.setattr("urllib.request.urlopen", denied)
    blocked, = connectivity.run_checks(ids=["elasticsearch"])
    assert [s["status"] for s in blocked["stages"]] == ["ok", "ng"]
    assert "403" in blocked["stages"][-1]["detail"]
    assert KEY not in str(blocked) and ES_CRED_URL not in str(blocked)


def test_embedding_auth_failure_leaves_vector_check_unattempted(boundaries):
    row, = connectivity.run_checks(True, ids=["embed"])
    assert [s["status"] for s in row["stages"]] == ["ok", "ok", "ng", "skipped"]
    assert "401" in row["stages"][2]["detail"]
    assert KEY not in str(row)


@pytest.mark.parametrize("cleanup", ["ok", "ng"])
def test_failed_index_write_reports_cleanup_separately(monkeypatch, cleanup):
    from sherpa.es import base

    calls = []

    def request(method, path, *args, **kwargs):
        calls.append(method)
        if method == "GET":
            raise urllib.error.HTTPError(path, 404, "missing", {}, io.BytesIO(b'{"error":{"type":"index_not_found_exception"}}'))
        if "_doc/" in path or (cleanup == "ng" and len(calls) == 4):
            raise ConnectionRefusedError(KEY)
        return {}

    monkeypatch.setattr(base, "_req", request)
    row, = connectivity.run_checks(path="ingest", ids=["store_roundtrip_es"], settings={})
    assert calls == ["DELETE", "PUT", "PUT", "DELETE"] + (["GET"] if cleanup == "ok" else [])
    assert [s["status"] for s in row["stages"]] == ["ok", "ok", "ng", "skipped", "skipped", "skipped", cleanup,
                                                     "ok" if cleanup == "ok" else "skipped"]
    assert KEY not in str(row)


@pytest.mark.parametrize("code,text,status", [(1, "HTTP 401 Unauthorized", "ng"), (None, "", "incomplete")])
def test_admin_stops_before_tools_on_ai_error(boundaries, monkeypatch, code, text, status):
    monkeypatch.setattr(connectivity, "_run_codex_once", lambda *a, **kw: (code, text))
    row, = connectivity.run_checks(True, path="codex", ids=["codex_tools"])
    assert row["status"] == status
    assert row["stages"][-2]["status"] == status
    assert row["stages"][-1]["status"] == "skipped"
    assert row["stages"][-1]["label"] == "資料一覧の呼び出し"
    if code:
        assert row["stages"][-2]["label"] == "認証"


def test_tool_call_before_timeout_still_shows_success(boundaries, monkeypatch):
    _fake_tool_turn(monkeypatch, rows=[{"status": "ok"}], answer=False, code=None)
    row, = connectivity.run_checks(True, path="codex", ids=["codex_tools"])
    assert row["status"] == "incomplete"
    assert [(s["label"], s["status"]) for s in row["stages"][-2:]] == [
        ("資料一覧の呼び出し", "ok"), ("Codex の終了", "incomplete")]


def test_failed_call_is_recorded_before_subsequent_timeout(boundaries, monkeypatch):
    from sherpa import ops_checks

    _fake_tool_turn(monkeypatch, rows=[{"status": "error", "error_kind": "read_failed"}], answer=False, code=None)
    items = ops_checks.select_items(["codex.codex_tools"])
    row, = ops_checks._run_group("codex", items, True, "admin", boundaries["sys"], None)
    assert row["failed_stage"] == "資料一覧の呼び出し"
    assert [(s["label"], s["status"]) for s in row["stages"][-2:]] == [
        ("資料一覧の呼び出し", "ng"), ("Codex の終了", "incomplete")]
