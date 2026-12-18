"""make start（scripts/start.sh）が背景で起こしたプロセスの pid ファイルを待ってから生死を見る。
pid ファイルが遅れて書かれても失敗にせず、本当に起こせなかったときはプロセスも pid ファイルも残さない。
背景で起こす bash だけを、遅れる・書かずに終わる・書かずに居座る代わりに差し替える。
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from tests.contract.test_start_mcp_window import _app, listener  # noqa: F401

BASH = "/bin/bash"


def _fake_bash(tmp_path: Path, body: str) -> None:
    """launch_bg が呼ぶ bash の代わり。body の後に本物の bash を exec する（pid は変わらない）。"""
    fake = tmp_path / "fakebin" / "bash"
    fake.write_text(f"#!/bin/sh\n{body}\nexec {BASH} \"$@\"\n", encoding="utf-8")
    fake.chmod(0o755)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _run_start(tmp_path: Path, listener, body: str, extra_env: dict | None = None):  # noqa: F811
    root, env = _app(tmp_path)
    _fake_bash(tmp_path, body)
    alive = subprocess.Popen(["sleep", "60"])
    for name in ("app.pid", "worker.pid"):
        (tmp_path / "run" / name).write_text(str(alive.pid), encoding="utf-8")
    env["SHERPA_MCP_HTTP_PORT"] = str(listener(window=True))
    env.update(extra_env or {})
    try:
        r = subprocess.run([BASH, "scripts/start.sh"], cwd=root, env=env, capture_output=True, text=True, timeout=60)
    finally:
        alive.kill()
        alive.wait()
    return r


@pytest.mark.slow
def test_late_pidfile_is_not_judged_as_a_failed_start(tmp_path, listener):  # noqa: F811
    r = _run_start(tmp_path, listener, "sleep 3")
    pf = tmp_path / "run" / "answer.pid"
    started = int(pf.read_text(encoding="utf-8")) if pf.exists() else None
    try:
        assert r.returncode == 0, r.stdout + r.stderr
        assert "回答のワーカーを起動しました（アプリは起動済みのまま）" in r.stdout
        assert started is not None and _alive(started)
    finally:
        if started is not None and _alive(started):
            os.kill(started, 9)


@pytest.mark.slow
def test_launch_that_never_writes_the_pidfile_fails_and_leaves_nothing(tmp_path, listener):  # noqa: F811
    spawned = tmp_path / "spawned.pid"
    r = _run_start(tmp_path, listener, f'echo $$ > "{spawned}"\nexec sleep 60', {"SHERPA_PIDFILE_WAIT": "2"})
    pid = int(spawned.read_text(encoding="utf-8"))
    try:
        assert r.returncode == 1, r.stdout + r.stderr
        assert "回答のワーカーの起動に失敗しました" in r.stderr
        assert not (tmp_path / "run" / "answer.pid").exists()
        assert not _alive(pid)
    finally:
        if _alive(pid):
            os.kill(pid, 9)


@pytest.mark.slow
def test_launch_that_dies_before_writing_fails_without_waiting(tmp_path, listener):  # noqa: F811
    t0 = time.monotonic()
    r = _run_start(tmp_path, listener, "exit 1")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "回答のワーカーの起動に失敗しました" in r.stderr
    assert not (tmp_path / "run" / "answer.pid").exists()
    assert time.monotonic() - t0 < 8
