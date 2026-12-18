"""道具のプールの子が、親（道具のサーバー）の突然の終わりの後に残らないこと。本物の子のプロセスを起こして確かめる。"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.slow]

_PARENT = """
import os, time
from sherpa.mcp_http import pool as P
p = P.ToolPool(2, 10, 1)
ex = p._get()
for f in [ex.submit(os.getpid) for _ in range(4)]:
    f.result(timeout=120)
print(" ".join(str(c.pid) for c in ex._processes.values()), flush=True)
time.sleep(600)
"""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_pool_children_exit_when_the_parent_is_killed():
    proc = subprocess.Popen([sys.executable, "-c", _PARENT], cwd=Path(__file__).parents[2],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    kids: list[int] = []
    try:
        kids = [int(x) for x in proc.stdout.readline().split()]
        assert kids and all(_alive(k) for k in kids)
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=10)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and any(_alive(k) for k in kids):
            time.sleep(0.2)
        assert not [k for k in kids if _alive(k)]
    finally:
        if proc.poll() is None:
            proc.kill()
        for k in kids:
            if _alive(k):
                os.kill(k, signal.SIGKILL)
