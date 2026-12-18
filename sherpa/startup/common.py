"""起動時の処理の部品が共有する束縛（ロガー・利用者領域の置き場・初回の投入に使う整数の env の読み方）。"""
from __future__ import annotations

import logging
import os

from sherpa.runtime_deps import _USERS_DIR  # noqa: F401  兄弟の部品は common を通して引く


_log = logging.getLogger("sherpa")


def _env_int_in_range(name: str, lo: int, hi: int) -> int | None:
    """初回シード用の env 整数解析。未設定・非整数・範囲外は None（シードしない＝コード既定のまま）。"""
    raw = os.environ.get(name)
    if raw is None:
        return None
    try:
        v = int(raw.strip())
    except ValueError:
        return None
    return v if lo <= v <= hi else None
