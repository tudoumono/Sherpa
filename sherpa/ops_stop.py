"""管理画面のバックグラウンド処理を Web 停止時に中断する。"""
from __future__ import annotations

import logging
import subprocess
import threading
import time
from contextvars import ContextVar

_guard = threading.Lock()
_workers: dict[threading.Thread, threading.Event] = {}
_stop = ContextVar("ops_stop", default=None)


def start(name, task, *args):
    stop = threading.Event()

    def run():
        _stop.set(stop)
        try:
            task(*args)
        finally:
            with _guard:
                _workers.pop(threading.current_thread())

    worker = threading.Thread(target=run, name=name, daemon=True)
    with _guard:
        worker.start()
        _workers[worker] = stop


def shutdown(timeout=5.0):
    """実行中の確認・計測に停止を伝え、後片付けを待つ。"""
    deadline = time.monotonic() + timeout
    with _guard:
        workers = list(_workers)
        for event in _workers.values():
            event.set()
    for worker in workers:
        worker.join(max(0.0, deadline - time.monotonic()))
        if worker.is_alive():
            logging.getLogger("sherpa").warning("管理画面の処理の終了待ちが時間切れになりました %s", worker.name)


def stopping() -> bool:
    stop = _stop.get()
    return stop is not None and stop.is_set()


def communicate(proc, timeout, prompt=None):
    """停止時は呼び出し元の時間切れ時と同じ経路で子プロセス群を回収する。"""
    if _stop.get() is None:
        return proc.communicate(prompt, timeout=timeout)
    deadline = time.monotonic() + timeout
    while not stopping():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            return proc.communicate(prompt, timeout=min(remaining, 0.25))
        except subprocess.TimeoutExpired:
            prompt = None
    raise subprocess.TimeoutExpired(proc.args, timeout)
