"""Web の停止時にバックグラウンドの Codex とその子を残さない。"""
import subprocess
import sys
import threading

from sherpa import connectivity_codex, ops_stop


def test_shutdown_stops_codex_group_and_waits_for_cleanup(monkeypatch, tmp_path):
    launched = threading.Event()
    cleaned = threading.Event()
    calls = []
    parent = ("import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', "
              "'import time; time.sleep(12)']); print('ready', flush=True); p.wait()")

    class Child(subprocess.Popen):
        def communicate(self, *args, **kwargs):
            if not launched.is_set():
                assert self.stdout.readline().strip() == "ready"
                launched.set()
            return super().communicate(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", Child)

    def task():
        try:
            calls.append(connectivity_codex._run_codex_once([sys.executable, "-c", parent], {}, tmp_path))
        finally:
            cleaned.set()

    ops_stop.start("test-shutdown", task)
    try:
        assert launched.wait(timeout=5)
    finally:
        ops_stop.shutdown(timeout=3)
    assert cleaned.is_set()
    assert len(calls) == 1 and calls[0][0] is None
    assert not ops_stop.stopping()


def test_shutdown_stops_sandbox_probe(monkeypatch, tmp_path):
    from sherpa import ops_probes
    from sherpa.providers.codex import sandbox

    cli = tmp_path / "codex"
    cli.write_text("#!/bin/sh\necho ready\nsleep 20\n")
    cli.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    monkeypatch.setattr(sandbox, "_codex_sandbox_enabled", lambda: True)
    monkeypatch.setattr(sandbox, "_codex_clean_env", lambda *args: {"PATH": f"{tmp_path}:/bin"})
    launched = threading.Event()
    stopped = threading.Event()

    class Child(subprocess.Popen):
        def communicate(self, *args, **kwargs):
            if not launched.is_set():
                assert self.stdout.readline().strip() == "ready"
                launched.set()
            return super().communicate(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", Child)

    def task():
        try:
            ops_probes.sandbox_check(None, False)
        except subprocess.TimeoutExpired:
            stopped.set()

    ops_stop.start("test-sandbox", task)
    try:
        assert launched.wait(timeout=5)
    finally:
        ops_stop.shutdown(timeout=3)
    assert stopped.is_set()
