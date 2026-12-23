"""取り込み1回ごとの埋め込みの指定。自動再開時も同じ指定を使う。"""
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

Choice = Literal["normal", "defer", "fill"]
_current = ContextVar("ingest_embedding", default="normal")


class CostConfirmationRequired(Exception):
    """延期後の通常取り込みには費用の確認が必要。"""


@contextmanager
def selected(choice: Choice):
    if choice not in ("normal", "defer", "fill"):
        raise ValueError("埋め込みの指定が不正です")
    token = _current.set(choice)
    try:
        yield
    finally:
        _current.reset(token)


def deferred():
    return _current.get() == "defer"


def fill_only():
    return _current.get() == "fill"
