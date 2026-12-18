"""空きメモリの読み方（`/proc/meminfo`）と、回答用に残す線。取り込みの側と OCR のワーカーの両方が使う。

設計: docs/design/operations.md「OCR はメモリが足りないときどうなるか」
"""
from __future__ import annotations

from pathlib import Path

MEMINFO = Path("/proc/meminfo")
_MB = 1024 ** 2
_RESERVE_FRACTION = 0.10
_RESERVE_MIN_BYTES = int(1.5 * 1024 ** 3)


def meminfo_bytes(key: str, path: Path = MEMINFO) -> int | None:
    """`/proc/meminfo` の項目 `key`（`MemAvailable`・`MemTotal` など）をバイトで。読めない・項目が無いときは None。"""
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            name, _, rest = line.partition(":")
            if name == key:
                return int(rest.split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def meminfo_mb(key: str, path: Path = MEMINFO) -> int | None:
    """`meminfo_bytes` を MB で。"""
    value = meminfo_bytes(key, path)
    return None if value is None else value // _MB


def answer_reserve_bytes(total_bytes: int) -> int:
    """回答用に残す線（全体の 1 割か 1.5GB の大きい方）。"""
    return max(int(total_bytes * _RESERVE_FRACTION), _RESERVE_MIN_BYTES)
