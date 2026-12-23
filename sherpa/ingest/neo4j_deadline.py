"""グラフの道具 1 回の期限を、Neo4j の読み取りの問い合わせ（`world_neo4j._run_read_capped`）の待ちへ渡す。
設計: docs/design/codex.md「道具 1 回ごとに期限を付ける」
"""
from __future__ import annotations

import contextlib
import contextvars
import time

WRITE_TIMEOUT_S = 600.0   # ロック待ちを含む 1 トランザクションの上限
_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar("neo4j_query_deadline", default=None)


@contextlib.contextmanager
def query_deadline(deadline: float | None):
    """この中の読み取りの問い合わせの待ちを、`deadline`（`time.monotonic()` 系の絶対期限）までの残りに収める。None なら何もしない。"""
    token = _DEADLINE.set(deadline)
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def _raise_deadline() -> None:
    from ..grep_tool import GrepDeadlineExceeded
    raise GrepDeadlineExceeded("グラフの問い合わせがデッドラインを超えました")


def timeout_s(cap: float) -> float:
    """1 回の問い合わせの待ち: 期限が無ければ `cap`、あれば `cap` と残りの時間の小さい方。残りが無ければ `GrepDeadlineExceeded`。"""
    deadline = _DEADLINE.get()
    if deadline is None:
        return cap
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        _raise_deadline()
    return min(cap, remaining)


def raise_if_past() -> None:
    """期限を過ぎていれば `GrepDeadlineExceeded`（問い合わせが時間切れで止まった後に、期限切れとして返すため）。"""
    deadline = _DEADLINE.get()
    if deadline is not None and time.monotonic() >= deadline:
        _raise_deadline()
