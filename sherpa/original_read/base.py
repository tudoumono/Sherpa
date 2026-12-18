"""原本読取の共通の土台（サイズ上限・時間の予算・解析済みオブジェクトのキャッシュ）。"""
from __future__ import annotations

import contextlib
import contextvars
import os
import threading
import time
from collections import OrderedDict


# ---- サイズ上限（既定 50 MiB・env で上書き可）----

_MAX_BYTES_DEFAULT = 50 * 1024 * 1024


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        v = int(raw)
    except ValueError:
        return default
    return v if v > 0 else default


def _max_bytes() -> int:
    return _env_int("SHERPA_DOC_READ_MAX_BYTES", _MAX_BYTES_DEFAULT)


_SIZE_ERROR = {"error": "大きすぎて開けません（サイズ）"}


def _too_big_fd(f) -> bool:
    """`f` の `fstat` サイズが上限を超えるか。stat 不能はここでは判定しない（実際に読む箇所で捕まる）。"""
    try:
        return os.fstat(f.fileno()).st_size > _max_bytes()
    except OSError:
        return False
# 1 回の読取に使える時間（秒・env で上書き可）。超過したら明示エラーで止める
_MAX_SECONDS_DEFAULT = 10.0
_TIME_ERROR = {"error": "大きすぎて開けません（時間）"}


def _max_seconds() -> float:
    raw = os.environ.get("SHERPA_DOC_READ_MAX_SECONDS")
    try:
        v = float(raw) if raw is not None else _MAX_SECONDS_DEFAULT
    except ValueError:
        v = _MAX_SECONDS_DEFAULT
    return v if v > 0 else _MAX_SECONDS_DEFAULT


# 呼び出し元の絶対期限（`time.monotonic()` 系）。`call_deadline()` の中で呼んだ読取ループは `_TimeBudget.tick()` で期限切れを検知して打ち切る。
_CALL_DEADLINE: "contextvars.ContextVar[float | None]" = contextvars.ContextVar("doc_readers_call_deadline", default=None)


@contextlib.contextmanager
def call_deadline(deadline: float | None):
    """このブロックの間、読取ループの時間予算に呼び出し元の絶対期限を重ねる（`None` なら何もしない）。"""
    token = _CALL_DEADLINE.set(deadline)
    try:
        yield
    finally:
        _CALL_DEADLINE.reset(token)


class _TimeBudget:
    """読取ループの時間予算。`tick()` を要素ごとに呼び、超過したら True を返す。"""

    def __init__(self):
        self._t0 = time.monotonic()
        self._limit = _max_seconds()
        self._n = 0

    def tick(self, every: int = 256) -> bool:
        self._n += 1
        if self._n % every:
            return False
        deadline = _CALL_DEADLINE.get()
        if deadline is not None and time.monotonic() > deadline:
            return True
        return (time.monotonic() - self._t0) > self._limit


class _TimeOver(Exception):
    """読取の時間予算超過（呼び出し側が `_TIME_ERROR` に変換する）。"""


# ---- 解析済みオブジェクトのキャッシュ（fstat (dev, ino, mtime_ns, size) キー・LRU 8 件）----
# 同じファイルへの複数回の呼び出しで毎回 zip／XML を読み直さないための実行時キャッシュ（プロセス内のみ）

_CACHE_CAP = 8
_CACHE_ENTRY_MAX_BYTES = 8 * 1024 * 1024  # これより大きい入力はキャッシュしない
_CACHE_TOTAL_MAX_BYTES = 32 * 1024 * 1024  # 保持中の入力バイト合計の上限
_cache_lock = threading.Lock()
_cache: "OrderedDict[tuple, object]" = OrderedDict()


def _close_quiet(obj) -> None:
    close = getattr(obj, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _cached_load(f, loader):
    """`loader(f)` の結果を `f` の fstat キーで LRU（8 件）キャッシュする。
    命中: 今回の `f` を close して既存オブジェクトを返す。不命中: `loader(f)` を呼び、`f` の所有権は戻り値に移る（ここで close しない）。
    `loader` が例外なら登録しない。追い出しは参照を落とすだけで close しない。
    """
    try:
        st = os.fstat(f.fileno())
        key = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
        if st.st_size > _CACHE_ENTRY_MAX_BYTES:  # 大きな入力はキャッシュしない
            key = None
    except OSError:
        key = None
    if key is not None:
        with _cache_lock:
            obj = _cache.get(key)
            if obj is not None:
                _cache.move_to_end(key)
                hit = True
            else:
                hit = False
        if hit:
            _close_quiet(f)
            return obj
    obj = loader(f)
    if key is not None:
        with _cache_lock:
            _cache[key] = obj
            _cache.move_to_end(key)
            # 件数と、保持している入力バイト合計の両方で上限を掛ける
            while len(_cache) > _CACHE_CAP or sum(k[3] for k in _cache) > _CACHE_TOTAL_MAX_BYTES:
                if len(_cache) <= 1:
                    break
                _cache.popitem(last=False)  # 参照を落とすだけ（close しない）
    return obj
