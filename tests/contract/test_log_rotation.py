"""標準出力・標準エラーの受け取りとログ退避の契約。"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from sherpa import log_files

pytestmark = pytest.mark.contract

ROOT = Path(__file__).resolve().parents[2]


def _launch(path: Path, *command: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "sherpa.log_stream", str(path), *command],
        cwd=ROOT, start_new_session=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


def _wait_for(path: Path, expected: bytes) -> None:
    deadline = time.monotonic() + 5
    while True:
        try:
            if path.read_bytes() == expected:
                return
        except FileNotFoundError:
            pass
        if time.monotonic() > deadline:
            pytest.fail(f"{path.name} の末尾まで書かれませんでした")
        time.sleep(0.01)


def test_restart_keeps_history_and_delivers_both_streams_in_order(tmp_path):
    log = tmp_path / "ingest-worker.log"
    log.write_bytes(b"before\n")
    with _launch(log, "bash", "-c", 'echo $$; echo err >&2; printf tail') as worker:
        assert worker.wait(timeout=5) == 0, worker.stderr.read()
    _wait_for(log, f"before\n{worker.pid}\nerr\ntail".encode())


def test_short_lived_writer_rotates_at_configured_size_without_losing_a_line(tmp_path):
    log = tmp_path / "caddy.log"
    log_files.publish(tmp_path, {"log_max_mb": 1})
    initial = b"x" * (1024 * 1024 - 3) + b"\n"
    log.write_bytes(initial)
    with _launch(log, "bash", "-c", "echo a; echo b >&2; echo c") as worker:
        assert worker.wait(timeout=5) == 0, worker.stderr.read()
    _wait_for(log, b"b\nc\n")
    archive, = tmp_path.glob("caddy-*.log")
    assert archive.read_bytes() == initial + b"a\n"


def test_new_day_rotates_before_first_write(tmp_path):
    log = tmp_path / "mcp.log"
    log.write_bytes(b"yesterday\n")
    yesterday = time.time() - 86400 * 2
    os.utime(log, (yesterday, yesterday))
    with _launch(log, "bash", "-c", "echo today") as proc:
        assert proc.wait(timeout=5) == 0, proc.stderr.read()
    _wait_for(log, b"today\n")
    archive, = tmp_path.glob("mcp-*.log")
    assert archive.read_bytes() == b"yesterday\n"


@pytest.mark.parametrize("link", ["hard", "soft", "parent"])
def test_reader_rejects_links_before_starting_service(tmp_path, link):
    log = tmp_path / "api.log"
    original = tmp_path / "original"
    original.write_bytes(b"private\n")
    if link == "hard":
        log.hardlink_to(original)
    elif link == "soft":
        log.symlink_to(original)
    else:
        directory = tmp_path / "alias"
        directory.symlink_to(tmp_path, target_is_directory=True)
        log.write_bytes(original.read_bytes())
        log = directory / log.name
    marker = tmp_path / "started"
    with _launch(log, "bash", "-c", 'touch "$0"; echo bad', str(marker)) as proc:
        assert proc.wait(timeout=5) != 0
        assert b"private" not in proc.stderr.read()
    assert log.read_bytes() == original.read_bytes() == b"private\n"
    assert not marker.exists()


def test_write_error_does_not_kill_the_service(tmp_path):
    log = tmp_path / "answer-worker.log"
    with _launch(log, "bash", "-c", 'echo ready; read -r _; echo problem; read -r _; echo done') as proc:
        _wait_for(log, b"ready\n")
        log.rename(tmp_path / "old.log")
        log.symlink_to(tmp_path / "old.log")
        proc.stdin.write(b"\n")
        proc.stdin.flush()
        _wait_for(tmp_path / ".log-event-write", b"")
        log.unlink()
        proc.stdin.write(b"\n")
        proc.stdin.flush()
        assert proc.wait(timeout=5) == 0, proc.stderr.read()
    _wait_for(log, b"done\n")
    assert (tmp_path / "old.log").read_bytes() == b"ready\n"


def test_oversized_line_is_not_cut_across_files(tmp_path):
    log = tmp_path / "api.log"
    log_files.publish(tmp_path, {"log_max_mb": 1})
    data = b"a" * (1024 * 1024 + 10) + b"\n"
    with _launch(log, "cat") as proc:
        proc.communicate(data, timeout=5)
        assert proc.returncode == 0
    _wait_for(log, data)


def test_group_stop_flushes_last_line(tmp_path):
    log = tmp_path / "api.log"
    with _launch(log, "bash", "-c", "trap 'printf end >&2; exit 0' TERM; echo ready; read -r _") as proc:
        _wait_for(log, b"ready\n")
        os.killpg(proc.pid, signal.SIGTERM)
        assert proc.wait(timeout=5) == 0
    _wait_for(log, b"ready\nend")
