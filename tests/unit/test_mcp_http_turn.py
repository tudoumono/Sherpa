"""回答の側から HTTP の窓口へつなぐ: 鍵の流れ・config.toml の形・ターンの終わりの順を、本物の窓口（127.0.0.1）で確かめる。Codex 本体は起動しない。DB 到達不能なら skip。"""
from __future__ import annotations

import json
import os
import tomllib
from types import SimpleNamespace

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")

import httpx
import pytest

import test_codex_plan_turn as G
from test_mcp_http_server import _free_port, _run, window  # noqa: F401  (window は fixture)

from sherpa import tool_call_log
from sherpa.mcp_http import endpoint
from sherpa.providers.codex import mcp_http_turn as T, sandbox as SB
from sherpa.store import mcp_keys

pytestmark = pytest.mark.usefixtures("real_mcp_window")  # 本物の窓口・鍵の台帳を確かめる（共通の偽物を当てない）


def _st(tmp_path, port, **over):
    st = SimpleNamespace(
        codex_home=tmp_path / "home", sp=None, _ask_disabled=False, _layer=None, _rules=None,
        _mcp_budget_env={tool_call_log.ENV_DIR: str(tmp_path / "calls"), "SHERPA_MCP_TURN_ID": "tt1",
                         "SHERPA_MCP_TOOL_MAX_HITS": "30"},
        _wall_clock_limit_s=5400, _wall_clock_state={"hit": False}, uid="u1",
        turn_uid="tt1", popen_env={"PATH": "/usr/bin"}, _mcp_http=None)
    st.__dict__.update(over)
    return st


def _http(monkeypatch, port):
    monkeypatch.setenv(endpoint.PORT_ENV, str(port))


def _ctx():
    return SimpleNamespace(world="v1", conversation_id=1)


def _config(tmp_path, turn, name="cfg") -> str:
    SB._write_codex_authoring_config(tmp_path / name, ["/kb"], "low", True, "v1", None, mcp_http=turn)
    return (tmp_path / name / "config.toml").read_text()


def test_config_with_tools_and_no_window_key_is_refused(tmp_path):
    with pytest.raises(ValueError):
        _config(tmp_path, None)
    assert not (tmp_path / "cfg" / "config.toml").exists()


def test_sandbox_off_turn_uses_the_window_and_keeps_the_key_out_of_the_shell(window, tmp_path, monkeypatch):
    """サンドボックスなしの経路も窓口を使う。鍵は名前だけを引数に出し、モデルのシェルの env は core に絞って鍵を外す。"""
    port, _ = window
    made = []
    real = mcp_keys.issue_key
    monkeypatch.setattr(mcp_keys, "issue_key", lambda *a, **k: made.append(real(*a, **k)) or made[-1])
    _, env, calls = G._t(tmp_path, monkeypatch, [G._st("TH-NS", G._final("答えです。"))], "hw-nosb", 32103,
                         env={"SHERPA_CODEX_SANDBOX": "0", endpoint.PORT_ENV: str(port)})
    assert len(calls) == 1 and len(made) == 1 and env["completion"] != "failed"
    argv = calls[0]
    cs = [a for i, a in enumerate(argv) if i and argv[i - 1] == "-c"]
    assert f'mcp_servers.sherpa.url="http://127.0.0.1:{port}/mcp"' in cs
    assert f'mcp_servers.sherpa.bearer_token_env_var="{T.KEY_ENV}"' in cs
    assert 'shell_environment_policy.inherit = "core"' in cs
    assert f'shell_environment_policy.exclude = ["{T.KEY_ENV}"]' in cs
    assert f'mcp_servers.sherpa.http_headers.{T.ATTEMPT_HEADER}="1"' in cs
    assert not any(c.startswith(("mcp_servers.sherpa.command", "mcp_servers.sherpa.env")) for c in cs)
    assert made[0] not in " ".join(argv) and "SHERPA_MCP_SETTINGS" not in " ".join(argv)
    assert mcp_keys.lookup_key(made[0]) is None    # ターンの終わりに無効にした


def test_http_config_has_only_url_and_key_variable_name(window, tmp_path, monkeypatch):
    port, _ = window
    _http(monkeypatch, port)
    st = _st(tmp_path, port)
    turn = T.open_turn(_ctx(), st)
    try:
        key = turn.key
        text = _config(tmp_path, turn)
        sherpa = tomllib.loads(text)["mcp_servers"]["sherpa"]
        assert sherpa == {"url": f"http://127.0.0.1:{port}/mcp", "bearer_token_env_var": T.KEY_ENV,
                          "default_tools_approval_mode": "approve"}
        assert key not in text and tomllib.loads(text)["shell_environment_policy"]["inherit"] == "core"
        assert st.popen_env[T.KEY_ENV] == key
        assert key not in SB._codex_clean_env(tmp_path / "h", tmp_path / "t").values()
        row = mcp_keys.lookup_key(key)
        assert row["user_id"] == "u1" and row["world"] == "v1"
        ctx = row["context"]
        assert ctx["SHERPA_MCP_TOOL_MAX_HITS"] == "30" and ctx[tool_call_log.ENV_DIR] == str(tmp_path / "calls")
        assert not {"NEO4J_PASSWORD", "NEO4J_URI", "ES_URL", "SHERPA_MCP_SETTINGS"} & set(ctx)
        mcp_keys.validate_context(ctx)
    finally:
        T.finish_turn(st)


def test_unreachable_window_stops_the_turn_without_config_and_key(tmp_path, monkeypatch):
    _http(monkeypatch, _free_port())
    st = _st(tmp_path, 1)
    with pytest.raises(T.McpHttpUnreachable):
        T.open_turn(_ctx(), st)
    assert T.KEY_ENV not in st.popen_env and st._mcp_http.state == T.STATE_UNREACHABLE and st._mcp_http.key is None
    assert not (tmp_path / "home" / "config.toml").exists()


def test_turn_with_no_window_reads_documents_directly_without_config_and_key(tmp_path, monkeypatch):
    _http(monkeypatch, _free_port())
    _, env, calls = G._t(tmp_path, monkeypatch, [G._st("TH-HW", G._final("答えです。"))], "hw-down", 32101)
    assert len(calls) == 1 and not any("mcp_servers" in a for a in calls[0])
    assert "mcp_http_unreachable" not in [n["kind"] for n in env.get("notices") or []]
    assert env["completion"] != "failed"


def test_key_made_before_a_stop_is_revoked(window, tmp_path, monkeypatch):
    port, _ = window
    _http(monkeypatch, port)
    made = []
    real = mcp_keys.issue_key
    monkeypatch.setattr(mcp_keys, "issue_key", lambda *a, **k: made.append(real(*a, **k)) or made[-1])

    def boom(*_a, **_k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(SB, "_write_codex_authoring_config", boom)
    _, env, calls = G._t(tmp_path, monkeypatch, [G._st("TH-HK", G._final("答えです。"))], "hw-key", 32102)
    assert calls == [] and len(made) == 1
    assert mcp_keys.lookup_key(made[0]) is None


def test_end_of_turn_closes_then_revokes_then_marker_counts_as_missing(window, tmp_path, monkeypatch):
    port, app = window
    _http(monkeypatch, port)
    from sherpa import scope_sel
    st = _st(tmp_path, port, sp=scope_sel.ALL)
    turn = T.open_turn(_ctx(), st)
    key = turn.key
    calls = tmp_path / "calls"

    async def call(s):
        await s.call_tool("ripgrep_search", {"query": "TAX-RATE"})
    _run(port, key, call)
    (entry,) = [e for e in app.state.registry._entries.values() if e.key_id == mcp_keys.lookup_key(key)["id"]]
    entry.ctx.call_log_writer._seq += 1          # 書けなかった呼び出しが 1 回あった
    entry.ctx.call_log_writer._marker_dirty = True
    assert tool_call_log.merge_call_logs(calls, "tt1").missing == 0

    order = []
    real_revoke = mcp_keys.revoke_key

    def revoke(k):
        order.append(("revoke", tool_call_log.merge_call_logs(calls, "tt1").missing))
        return real_revoke(k)
    monkeypatch.setattr(mcp_keys, "revoke_key", revoke)
    T.finish_turn(st)
    T.finish_turn(st)                              # 2 回目は何もしない
    assert order == [("revoke", 1)]                # 無効にした時点で、印の行はもう書かれている
    assert mcp_keys.lookup_key(key) is None and T.KEY_ENV not in st.popen_env
    assert not [e for e in app.state.registry._entries.values() if e.key_id == entry.key_id]
    with pytest.raises(PermissionError):
        app.state.registry.entry_for(key, entry.key_id, "s")


def test_close_endpoint_checks_the_same_key_and_cannot_close_another(window):
    port, app = window
    a = mcp_keys.issue_key({}, user_id="u1", world="v1", ttl_sec=300)
    b = mcp_keys.issue_key({}, user_id="u1", world="v1", ttl_sec=300)

    async def one(s):
        await s.list_tools()
    _run(port, a, one)
    _run(port, b, one)
    a_id, b_id = mcp_keys.lookup_key(a)["id"], mcp_keys.lookup_key(b)["id"]

    def held(i):
        return sum(1 for e in app.state.registry._entries.values() if e.key_id == i)

    def post(key=None, host=None):
        h = {}
        if key:
            h["Authorization"] = f"Bearer {key}"
        if host:
            h["Host"] = host
        return httpx.post(f"http://127.0.0.1:{port}{endpoint.CLOSE_PATH}", headers=h, trust_env=False, timeout=10)

    assert post().status_code == 401 and post("smk_nope").status_code == 401
    assert post(a, host=f"evil.example:{port}").status_code == 421
    assert held(a_id) == 1 and held(b_id) == 1
    r = post(b)
    assert r.status_code == 200 and r.json() == {"closed": 1}
    assert held(a_id) == 1 and held(b_id) == 0
    mcp_keys.revoke_key(a)
    mcp_keys.revoke_key(b)
    assert post(b).status_code == 401              # 無効にした鍵では閉じる口も通らない


def test_revoked_even_when_the_close_endpoint_does_not_answer(window, tmp_path, monkeypatch):
    port, _ = window
    _http(monkeypatch, port)
    st = _st(tmp_path, port)
    turn = T.open_turn(_ctx(), st)
    key = turn.key
    turn.port = _free_port()
    T.finish_turn(st)
    assert mcp_keys.lookup_key(key) is None


def test_real_codex_reads_the_http_config_and_attempt_argv(window, tmp_path, monkeypatch):
    """http を選んだときの config.toml と実行ごとの -c を、本物の codex が設定として読めること（モデルは呼ばない）。"""
    import shutil
    import subprocess

    from sherpa.providers.codex import codex_attempt
    codex = shutil.which("codex")
    if codex is None:
        pytest.skip("codex が PATH に無い")
    port, _ = window
    _http(monkeypatch, port)
    st = _st(tmp_path, port, _attempt_no=3, argv_base=["codex", "exec"], thread_id=None, resume_sid=None)
    turn = T.open_turn(_ctx(), st)
    try:
        text = _config(tmp_path, turn, "home")
        argv = codex_attempt._build_argv(st, False)
    finally:
        T.finish_turn(st)
    assert not any("env." in a for a in argv) and f'http_headers.{T.ATTEMPT_HEADER}="3"' in " ".join(argv)
    cs = [a for i, a in enumerate(argv) if i and argv[i - 1] == "-c"]
    cmd = [codex] + [x for c in cs for x in ("-c", c)] + ["mcp", "get", "sherpa", "--json"]
    r = subprocess.run(cmd, env={**os.environ, "CODEX_HOME": str(tmp_path / "home")}, capture_output=True,
                       text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout)
    assert got["transport"]["url"] == f"http://127.0.0.1:{port}/mcp"
    assert text.count("url =") == 1


def test_attempt_header_sets_only_the_attempt_number_in_the_context(window):
    port, app = window
    key = mcp_keys.issue_key({"SHERPA_MCP_SCOPE": "4期/00_共通", "SHERPA_MCP_LAYER": "code"},
                             user_id="u1", world="v1", ttl_sec=300)

    async def go(s):
        await s.list_tools()
    for headers in ({"X-Sherpa-Attempt-No": "2"},
                    {"X-Sherpa-Attempt-No": "x", "X-Sherpa-Scope": "other", "X-Sherpa-Layer": "docs"},
                    {"X-Sherpa-Attempt-No": "-1"}, {"X-Sherpa-Attempt-No": "0"}):
        _run_with_headers(port, key, go, headers)
    kid = mcp_keys.lookup_key(key)["id"]
    ctxs = [e.ctx for e in app.state.registry._entries.values() if e.key_id == kid]
    attempts = sorted(c.get("SHERPA_MCP_ATTEMPT_NO") for c in ctxs)
    assert attempts == ["", "", "", "2"]               # 不正な値（数字でない・負・0）は捨てる。接続ごとに別のセッション
    for c in ctxs:
        assert c.get("SHERPA_MCP_SCOPE") == "4期/00_共通" and c.get("SHERPA_MCP_LAYER") == "code"


def _run_with_headers(port, key, fn, headers):
    import asyncio

    import httpx2
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async def go():
        client = httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}", **headers}, trust_env=False)
        async with streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=client) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                return await fn(session)
    return asyncio.run(go())


def test_real_codex_reads_the_sandbox_off_http_args(tmp_path):
    """サンドボックスなしの経路の `-c` の引数を、本物の codex が窓口の登録として読めること（モデルは呼ばない）。"""
    import shutil
    import subprocess
    codex = shutil.which("codex")
    if codex is None:
        pytest.skip("codex が PATH に無い")
    port = _free_port()
    (tmp_path / "home").mkdir()
    r = subprocess.run([codex, *T.http_config_args(port), "mcp", "get", "sherpa", "--json"],
                       env={**os.environ, "CODEX_HOME": str(tmp_path / "home")}, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout)
    assert got["transport"]["url"] == f"http://127.0.0.1:{port}/mcp"
    assert got["transport"].get("bearer_token_env_var") == T.KEY_ENV


def test_something_else_on_the_port_is_not_the_window_and_the_turn_stops_before_a_key(window, tmp_path, monkeypatch):
    """同じポートで窓口でない HTTP のサーバーが応答していても窓口とみなさず、鍵を作らずに止める。本物の窓口は窓口とみなす。"""
    import http.server
    import threading

    class Plain(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(401 if self.path == "/mcp" else 200)
            self.send_header("WWW-Authenticate", 'Bearer realm="x"')
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *a):
            pass

    port, _ = window
    assert endpoint.probe(port) == endpoint.WINDOW
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Plain)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        other = srv.server_address[1]
        assert endpoint.probe(other) == endpoint.OTHER and not endpoint.reachable(other)
        _http(monkeypatch, other)
        made = []
        monkeypatch.setattr(mcp_keys, "issue_key", lambda *a, **k: made.append(1) or "smk_x")
        st = _st(tmp_path, other)
        with pytest.raises(T.McpHttpUnreachable):
            T.open_turn(_ctx(), st)
        assert made == [] and T.KEY_ENV not in st.popen_env
    finally:
        srv.shutdown()
        srv.server_close()
    assert endpoint.probe(_free_port()) == endpoint.DOWN


def test_missing_clock_is_not_reported_as_connection_failure(window, tmp_path, monkeypatch):
    _http(monkeypatch, window[0])
    st = _st(tmp_path, window[0])
    del st._wall_clock_state
    with pytest.raises(T.McpPreparationError, match="制限時間の設定"):
        T.open_turn(_ctx(), st)
    assert st._mcp_http.key is None and T.KEY_ENV not in st.popen_env


def test_ocr_probe_can_issue_a_scoped_turn(window, tmp_path, monkeypatch):
    from sherpa import worlds
    from test_ocr_page_live_check import M as live
    _http(monkeypatch, window[0])
    with worlds.pin_world_root(live.WORLD, tmp_path):
        st = live._open_key("probe", tmp_path)
        try:
            context = mcp_keys.lookup_key(st._mcp_http.key)["context"]
            assert context["SHERPA_MCP_SCOPE"] == "in"
            assert st._wall_clock_state["deadline"] > 0
        finally:
            live._close_keys([st])
