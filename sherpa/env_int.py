"""環境変数の数値の読み取り（依存を持たない末端モジュール）。"""
from __future__ import annotations

import os
from typing import Callable, TypeVar

_N = TypeVar("_N", int, float)


def env_int(name: str, default: int, lo: int, hi: int) -> int:
    """security-limit 系 env の整数解析。範囲 [lo, hi] 外・非整数は既定値へ戻す（負値がスライス上限として反転して上限が無効になるのを防ぐ）。
    既定値自体も [lo, hi] にクランプする。未設定も既定値。
    """
    default = max(lo, min(default, hi))
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        v = int(raw)
    except ValueError:
        return default
    return v if lo <= v <= hi else default


def env_positive(name: str, default: _N, cast: Callable[[str], _N]) -> _N:
    """env の正の数を `cast`（`int`・`float`）で読む。未設定・空・数でない・0 以下は既定値。"""
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        v = cast(raw)
    except ValueError:
        return default
    return v if v > 0 else default
