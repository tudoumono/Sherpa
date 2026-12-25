"""macOS の空きメモリの読み取り（`ingest/mem_guard.py`）で、`vm_stat` の結果を使い回す条件の単体テスト。"""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from sherpa.ingest import background, mem_guard

_GB = 1024 ** 3
_AMPLE, _NEAR, _LOW = 8 * _GB, 2 * _GB, _GB // 2          # 全体 16GB＝下限 1.6GB・使い回しは 3.2GB 以上


@pytest.fixture
def mac(monkeypatch):
    """偽の時計と偽の `vm_stat`。`free` は次に測る値（例外なら送出）、`runs` は起動した回数。"""
    state = SimpleNamespace(now=100.0, free=_AMPLE, runs=0)

    def run(cmd, **_kw):
        assert cmd == ["vm_stat"]
        state.runs += 1
        if isinstance(state.free, Exception):
            raise state.free
        return SimpleNamespace(stdout="Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
                                      f"Pages free: {state.free // 16384}.\n")

    def sleep(sec):
        state.now += sec
    monkeypatch.setattr(mem_guard, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(mem_guard, "time", SimpleNamespace(monotonic=lambda: state.now, sleep=sleep))
    monkeypatch.setattr(mem_guard, "subprocess",
                        SimpleNamespace(run=run, SubprocessError=subprocess.SubprocessError))
    monkeypatch.setattr(mem_guard, "total_bytes", lambda: 16 * _GB)
    monkeypatch.setattr(mem_guard, "_vm_stat_last", None)
    return state


def test_ample_reading_is_reused_only_for_a_short_time(mac):
    assert all(mem_guard.memory_ok() for _ in range(20))
    assert mac.runs == 1
    mac.free = _LOW
    mac.now += mem_guard._VM_STAT_REUSE_SEC
    assert mem_guard.memory_ok() is False                 # 期限が過ぎたら、減ったことに気づく
    assert mac.runs == 2


@pytest.mark.parametrize("free,ok", [(_NEAR, True), (_LOW, False), (OSError("no vm_stat"), True)],
                         ids=["near_floor", "low", "unreadable"])
def test_near_floor_low_and_unreadable_are_measured_every_time(mac, free, ok):
    mac.free = free
    assert [mem_guard.memory_ok() for _ in range(3)] == [ok] * 3
    assert mac.runs == 3


def test_unknown_total_memory_is_measured_every_time(mac, monkeypatch):
    monkeypatch.setattr(mem_guard, "total_bytes", lambda: None)
    assert [mem_guard.available_bytes() for _ in range(2)] == [_AMPLE] * 2
    assert mac.runs == 2


def test_low_memory_wait_resumes_as_soon_as_memory_recovers(mac, monkeypatch):
    mac.free = _LOW
    slept = []

    def sleep(sec):
        slept.append(sec)
        mac.now += sec
        if len(slept) == 3:
            mac.free = _AMPLE
    monkeypatch.setattr(mem_guard.time, "sleep", sleep)
    assert mem_guard.wait_for_free_memory("テスト") is True
    assert slept == [mem_guard._POLL_SEC] * 3


def test_stop_request_ends_the_wait_while_memory_is_low(mac, monkeypatch):
    mac.free = _LOW
    monkeypatch.setattr(background, "stop_requested", lambda: True)
    started = mac.now
    assert mem_guard.wait_for_free_memory("テスト") is True
    assert mac.now - started == mem_guard._POLL_SEC


def test_linux_reads_meminfo_every_time_without_vm_stat(mac, monkeypatch):
    reads = iter([_AMPLE, _LOW])
    monkeypatch.setattr(mem_guard, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(mem_guard.mem_free, "meminfo_bytes", lambda key: next(reads))
    assert [mem_guard.memory_ok(), mem_guard.memory_ok()] == [True, False]
    assert mac.runs == 0
