"""make start（scripts/start.sh）が道具のサーバー（HTTP の窓口）のポートを見て、管理の外の窓口は使い、窓口でないものが使っていれば止まる。
外部の境界（docker・窓口の HTTP の応答・アプリとワーカーのプロセス）だけを差し替える。
"""
from __future__ import annotations

import http.server
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


class _Handler(http.server.BaseHTTPRequestHandler):
    window = True

    def _send(self, status, body, auth=None):
        self.send_response(status)
        if auth:
            self.send_header("WWW-Authenticate", auth)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.window and self.path == "/mcp":
            self._send(401, b'{"error": "invalid_token"}', 'Bearer error="invalid_token"')
        else:
            self._send(200, b"{}")

    def do_POST(self):
        if self.window and self.path == "/close":
            self._send(401, b'{"error":"invalid_key"}')
        else:
            self._send(200, b"{}")

    def log_message(self, *a):
        pass


@pytest.fixture
def listener():
    """127.0.0.1 の空いたポートで応答する HTTP のサーバー。`window` で窓口と同じ応答にするかを決める。"""
    servers = []

    def start(window: bool) -> int:
        handler = type("H", (_Handler,), {"window": window})
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return srv.server_address[1]
    yield start
    for srv in servers:
        srv.shutdown()
        srv.server_close()


def _app(tmp_path: Path) -> tuple[Path, dict]:
    """start.sh と読み込む部品だけを持つアプリのフォルダ。アプリとワーカーは動いている扱い（同じ sleep のプロセス）。
    回答のワーカーの起動の台本（scripts/run-answer-worker.sh）は sleep を exec するだけの代わりを置く。"""
    root = tmp_path / "app"
    for rel in ("scripts/start.sh", "scripts/run-common.sh", "scripts/lib/install_state.sh", "scripts/lib/req_hash.sh",
                "scripts/lib/restore_state.sh"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, root / rel)
    for rel, text in (("requirements.txt", "pytest\n"), ("constraints.txt", "\n"),
                      ("data/.installed", "version=1\ncommit=c\n"), (".env", "")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    runner = root / "scripts" / "run-answer-worker.sh"
    runner.write_text("#!/bin/sh\nexec sleep 60\n", encoding="utf-8")
    runner.chmod(0o755)
    py = root / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    py.chmod(0o755)
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    (bindir / "docker").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (bindir / "docker").chmod(0o755)
    run = tmp_path / "run"
    run.mkdir()
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "SHERPA_ENV_FILE": str(root / ".env"),
           "RUN_DIR": str(run), "APP_PID_FILE": str(run / "app.pid"),
           "APP_PROC_NEEDLE": "sleep", "WORKER_PID_FILE": str(run / "worker.pid"), "WORKER_PROC_NEEDLE": "sleep",
           "ANSWER_PID_FILE": str(run / "answer.pid"), "ANSWER_PROC_NEEDLE": "sleep"}
    return root, env


@pytest.mark.slow
def test_start_uses_a_window_running_outside_and_stops_on_something_else(tmp_path, listener):
    root, env = _app(tmp_path)
    alive = subprocess.Popen(["sleep", "60"])
    try:
        for name in ("app.pid", "worker.pid", "answer.pid"):
            (tmp_path / "run" / name).write_text(str(alive.pid), encoding="utf-8")
        env["SHERPA_MCP_HTTP_PORT"] = str(listener(window=True))
        r = subprocess.run(["bash", "scripts/start.sh"], cwd=root, env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "管理の外で動いているもの" in r.stdout and "既に起動しています" in r.stdout
        assert not (tmp_path / "run" / "mcp.pid").exists()

        env["SHERPA_MCP_HTTP_PORT"] = str(listener(window=False))
        r = subprocess.run(["bash", "scripts/start.sh"], cwd=root, env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 1, r.stdout + r.stderr
        assert "道具のサーバーでない別のものが使っています" in r.stderr
        assert not (tmp_path / "run" / "mcp.pid").exists()
    finally:
        alive.kill()
        alive.wait()


@pytest.mark.slow
def test_start_starts_only_the_missing_answer_worker_while_the_app_runs(tmp_path, listener):
    """アプリ・取り込みワーカー・道具のサーバーが動いていて回答のワーカーだけが止まっていれば、回答のワーカーだけを起こす。"""
    root, env = _app(tmp_path)
    alive = subprocess.Popen(["sleep", "60"])
    started = None
    try:
        for name in ("app.pid", "worker.pid"):
            (tmp_path / "run" / name).write_text(str(alive.pid), encoding="utf-8")
        env["SHERPA_MCP_HTTP_PORT"] = str(listener(window=True))
        r = subprocess.run(["bash", "scripts/start.sh"], cwd=root, env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "回答のワーカーを起動しました（アプリは起動済みのまま）" in r.stdout
        started = int((tmp_path / "run" / "answer.pid").read_text(encoding="utf-8"))
        assert started != alive.pid
    finally:
        alive.kill()
        alive.wait()
        if started is not None:
            try:
                os.kill(started, 9)
            except ProcessLookupError:
                pass
