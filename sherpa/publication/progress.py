"""公開状態の確認と原本再照合の実行中だけ、件数と更新時刻を保持する。"""
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from time import monotonic

_current = ContextVar("publication_progress", default=None)
_active = {}
_lock = Lock()


@contextmanager
def track(world, task):
    key = (world, task)
    start = monotonic()
    token = _current.set((key, start))
    with _lock:
        _active[key] = (start, start, "公開記録を確認中", None, None)
    try:
        yield
    finally:
        _current.reset(token)
        with _lock:
            if _active.get(key, (None,))[0] == start:
                del _active[key]


def report(phase, count=None, total=None):
    task = _current.get()
    if task:
        key, start = task
        with _lock:
            if _active.get(key, (None,))[0] == start:
                _active[key] = (start, monotonic(), phase, count, total)


def counter(phase):
    if _current.get():
        report(phase)
        return lambda count: report(phase, count)


def message(world, task):
    with _lock:
        item = _active.get((world, task))
    if not item:
        return ""
    start, updated, phase, count, total = item
    now = monotonic()
    elapsed, age = int(now - start), int(now - updated)
    if count is not None:
        phase += f"　{count:,} 件" if total is None else f"　{count:,} / {total:,} 件"
    if total and count is not None and 0 <= count <= total:
        phase += f"（この工程の {count * 100 // total}%・残り {total - count:,} 件）"
    text = f"{phase}　経過 {elapsed // 60}分{elapsed % 60}秒　最終更新 {age}秒前"
    if age >= 30:
        text += "（進捗の更新が止まっています）"
    return text
