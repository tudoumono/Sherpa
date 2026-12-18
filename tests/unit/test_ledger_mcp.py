"""台帳の評価が道具のサーバー（HTTP の窓口）を起こし、応答を確かめてから API・取り込みワーカー・回答のワーカーを起こし、終わりに止めること。"""
from __future__ import annotations

import argparse
import http.server
import json
from pathlib import Path
import socket
import subprocess
import threading
from types import SimpleNamespace

import pytest

from scripts.bench import ledger_eval, ledger_mcp
from sherpa.mcp_http import endpoint


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _WindowHandler(http.server.BaseHTTPRequestHandler):
    """窓口の代役。鍵なしの GET /mcp と POST /close に、本物と同じ 401 を返す。"""

    def do_GET(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Bearer error="invalid_token"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        body = json.dumps({"error": "invalid_key"}).encode()
        self.send_response(401)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class FakeProcesses:
    """プロセスの起動（subprocess.Popen）の代役。窓口として起こされたものは serve_window のとき代役の窓口を立てる。"""

    def __init__(self, serve_window=True, window_exits=False, answer_exits=False):
        self.serve_window, self.window_exits, self.answer_exits = serve_window, window_exits, answer_exits
        self.launched, self.stopped = [], []
        outer = self

        class Proc:
            def __init__(self, argv, *, cwd=None, env=None, stdout=None, stderr=None):
                self.argv, self.env, self.code, self.httpd = argv, env, None, None
                self.name = ("window" if "sherpa.mcp_http" in argv else "api" if "uvicorn" in argv
                             else "answer" if "sherpa.answer_worker" in argv else "ingest")
                self.pid, self.log = 4000 + len(outer.launched), getattr(stdout, "name", None)
                outer.launched.append(self)
                if self.name == "answer" and outer.answer_exits:
                    self.code = 1
                elif self.name == "window" and outer.window_exits:
                    self.code = 1
                elif self.name == "window" and outer.serve_window:
                    port = int(env[endpoint.PORT_ENV])
                    self.httpd = http.server.ThreadingHTTPServer((endpoint.HOST, port), _WindowHandler)
                    threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

            def poll(self):
                return self.code

            def terminate(self):
                outer.stopped.append(self.name)
                if self.httpd is not None:
                    self.httpd.shutdown()
                    self.httpd.server_close()
                self.code = -15

            def wait(self, timeout=None):
                return self.code

            def kill(self):
                self.code = -9

        self.Popen = Proc

    def names(self):
        return [p.name for p in self.launched]


class FakeAPI:
    """API の HTTP の代役。healthz は応答済み。"""

    def request(self, method, path, payload=None, *, stream=False, timeout=None):
        return {"ok": True}

    def login(self, secret):
        pass


def _runner(monkeypatch, tmp_path: Path, procs: FakeProcesses, beats=True):
    """`beats` は、起こした回答のワーカーが心拍の表に載るか（表の読み取りの代役）。"""
    monkeypatch.setattr(subprocess, "Popen", procs.Popen)
    monkeypatch.setattr(ledger_mcp, "answer_worker_ready",
                        lambda env, pid: beats and any(p.name == "answer" and p.pid == pid for p in procs.launched))
    monkeypatch.setattr(ledger_eval, "checkout_guard", lambda runner: "head")
    state = tmp_path / "runtime"
    state.mkdir()
    (state / "prepared.json").write_text(json.dumps({"schema_bootstrap_approved": True, "project": ledger_eval.PROJECT,
                                                     "database": ledger_eval.DATABASE, "pg_port": 15433}))
    args = SimpleNamespace(pg_port=15433, api_port=_free_port(), mcp_port=_free_port(),
                           mcp_env=[("SHERPA_MCP_TOOL_DEADLINE_SEC", "2")])
    runner = SimpleNamespace(args=args, state=state, out=tmp_path, project=ledger_eval.PROJECT, api=FakeAPI(),
                             env={"PATH": "/usr/bin"},
                             credential=state / "admin-private.json", secret={"password": "x"},
                             containers=lambda: [1, 2, 3], check_database=lambda: None)
    runner.base_env = lambda: ledger_eval.Runner.base_env(runner)
    runner.server_env = lambda style: ledger_eval.Runner.server_env(runner, style)
    return runner


@pytest.mark.usefixtures("real_mcp_window")  # 窓口の起動と応答を確かめる
def test_window_is_started_and_answers_before_the_api_and_everything_stops_at_the_end(monkeypatch, tmp_path: Path):
    procs = FakeProcesses()
    runner = _runner(monkeypatch, tmp_path, procs)
    port = runner.args.mcp_port
    with ledger_eval.Runner.server(runner, "plan_main"):
        assert endpoint.probe(port) == endpoint.WINDOW
        assert procs.names() == ["window", "api", "ingest", "answer"]
        for proc in procs.launched:  # 窓口・API・取り込みワーカー・回答のワーカーに、同じ窓口の宛先と道具の設定が渡る
            assert proc.env[endpoint.PORT_ENV] == str(port) and proc.env["SHERPA_MCP_TOOL_DEADLINE_SEC"] == "2"
    assert procs.stopped == ["answer", "ingest", "api", "window"]
    assert endpoint.probe(port) == endpoint.DOWN
    assert (tmp_path / "runtime" / "mcp-plan_main.log").is_file()
    logs = {p.name: Path(p.log) for p in procs.launched if p.name != "window"}  # 回答のワーカーのログは API のログと同じ置き場
    assert logs["answer"].parent == logs["api"].parent == tmp_path / "runtime" and logs["answer"] != logs["api"]


@pytest.mark.usefixtures("real_mcp_window")  # 窓口の起動と応答を確かめる
@pytest.mark.parametrize("answer_exits,message", [
    (False, "回答のワーカー 起動待ちが上限"),  # 起きたが心拍の表に載らない
    (True, "回答のワーカー 起動失敗"),        # 起きてすぐ終わった
])
def test_answer_worker_that_is_not_alive_stops_everything_before_any_question(monkeypatch, tmp_path: Path,
                                                                               answer_exits, message):
    monkeypatch.setattr(ledger_mcp, "ANSWER_WAIT_SEC", 0.2)
    monkeypatch.setattr(ledger_mcp, "POLL_SEC", 0.05)
    procs = FakeProcesses(answer_exits=answer_exits)
    runner = _runner(monkeypatch, tmp_path, procs, beats=False)
    asked = []
    with pytest.raises(ledger_eval.EvalError, match=message):
        with ledger_eval.Runner.server(runner, "plan_main"):
            asked.append("question")
    assert asked == [] and procs.stopped == ["answer", "ingest", "api", "window"]


@pytest.mark.usefixtures("real_mcp_window")  # 窓口の起動と応答を確かめる
def test_interrupt_while_questions_run_leaves_no_process(monkeypatch, tmp_path: Path):
    procs = FakeProcesses()
    runner = _runner(monkeypatch, tmp_path, procs)
    with pytest.raises(KeyboardInterrupt):
        with ledger_eval.Runner.server(runner, "plan_main"):
            raise KeyboardInterrupt
    assert procs.stopped == ["answer", "ingest", "api", "window"]


def test_usage_limit_written_by_the_answer_worker_during_a_trial_is_read(tmp_path: Path):
    (tmp_path / "api-plan_main.log").write_text("前の試行: usage limit reached\n")
    (tmp_path / "answer-worker-plan_main.log").write_text("前の試行の行\n")
    marks = ledger_mcp.log_marks(tmp_path, "plan_main")
    assert not ledger_eval.LIMIT_RE.search(ledger_mcp.log_since(marks))  # 試行の前の行は読まない
    with (tmp_path / "answer-worker-plan_main.log").open("a") as log:
        log.write("codex: You've hit your usage limit\n")
    assert ledger_eval.LIMIT_RE.search(ledger_mcp.log_since(marks))


@pytest.mark.usefixtures("real_mcp_window")  # 窓口の起動と応答を確かめる
@pytest.mark.parametrize("serve_window,window_exits,message", [
    (False, False, "道具のサーバー 起動待ちが上限"),  # 起きたが応答しない
    (False, True, "道具のサーバー 起動失敗"),        # 起きてすぐ終わった
])
def test_window_that_does_not_answer_stops_before_the_api_and_any_question(monkeypatch, tmp_path: Path,
                                                                             serve_window, window_exits, message):
    monkeypatch.setattr(ledger_mcp, "WINDOW_WAIT_SEC", 0.2)
    monkeypatch.setattr(ledger_mcp, "POLL_SEC", 0.05)
    procs = FakeProcesses(serve_window=serve_window, window_exits=window_exits)
    runner = _runner(monkeypatch, tmp_path, procs)
    asked = []
    with pytest.raises(ledger_eval.EvalError, match=message):
        with ledger_eval.Runner.server(runner, "plan_main"):
            asked.append("question")
    assert asked == [] and procs.names() == ["window"] and procs.stopped == ["window"]


def test_window_port_held_by_something_else_is_refused_without_starting(monkeypatch, tmp_path: Path):
    procs = FakeProcesses()
    monkeypatch.setattr(subprocess, "Popen", procs.Popen)

    class Other(http.server.BaseHTTPRequestHandler):  # 窓口でない別の HTTP のもの
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    other = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Other)
    threading.Thread(target=other.serve_forever, daemon=True).start()
    try:
        with pytest.raises(ledger_eval.EvalError, match="使用中"):
            with ledger_mcp.window({}, other.server_address[1], tmp_path / "mcp.log"):
                pass
    finally:
        other.shutdown()
        other.server_close()
    assert procs.launched == []


def test_mcp_env_accepts_only_tool_settings():
    assert ledger_mcp.mcp_env_item("SHERPA_MCP_TOOL_DEADLINE_SEC=2") == ("SHERPA_MCP_TOOL_DEADLINE_SEC", "2")
    for bad in ("OPENAI_API_KEY=x", "SHERPA_MCP_TOOL_DEADLINE_SEC", "SHERPA_MCP_HTTP_PORT=1"):
        with pytest.raises(argparse.ArgumentTypeError):
            ledger_mcp.mcp_env_item(bad)


def test_turn_key_is_refused_and_secret_named_settings_keep_no_value_in_the_record():
    from sherpa.providers.codex.mcp_http_turn import KEY_ENV
    with pytest.raises(argparse.ArgumentTypeError):
        ledger_mcp.mcp_env_item(f"{KEY_ENV}=k")
    args = SimpleNamespace(mcp_env=[("SHERPA_MCP_TOOL_DEADLINE_SEC", "2"), ("SHERPA_MCP_FAKE_TOKEN", "v-secret")])
    recorded = ledger_mcp.tool_conditions(args, ledger_eval.env_identity)
    assert recorded == {"mcp_env": {"SHERPA_MCP_TOOL_DEADLINE_SEC": "2"}, "mcp_env_secret_names": ["SHERPA_MCP_FAKE_TOKEN"]}
    assert "v-secret" not in json.dumps(recorded)


def test_calls_are_saved_from_the_last_answer_and_absence_is_recorded(tmp_path: Path):
    calls = {"v": 1, "calls": 2, "route": [{"tool": "es_search", "deadline": "partial"}]}

    class API:
        def __init__(self, found):
            self.found, self.paths = found, []

        def request(self, method, path, payload=None, *, stream=False, timeout=None):
            self.paths.append(path)
            if not self.found:
                raise ledger_eval.EvalError("API GET: HTTP 404")
            return {"detail": {"calls": calls}}

    conv = {"messages": [{"id": 3, "role": "user"}, {"id": 4, "role": "assistant"}, {"id": 6, "role": "assistant"}]}
    api = API(True)
    ledger_mcp.save_conversation(api, tmp_path, 9, conv, ledger_eval.dump)
    assert api.paths == ["/conversations/9/messages/6/investigation?format=json"]
    assert json.loads((tmp_path / "calls.json").read_text()) == calls
    assert json.loads((tmp_path / "conversation.json").read_text()) == conv
    ledger_mcp.save_conversation(API(False), tmp_path, 9, conv, ledger_eval.dump)
    assert json.loads((tmp_path / "calls.json").read_text()) == {"absent": "no_record"}
