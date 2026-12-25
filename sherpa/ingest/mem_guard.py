"""取り込みのメモリの守り。LibreOffice（soffice）1 本のメモリの上限と、空きメモリを見て待つ処理。

- soffice の上限: Linux だけ、子に `RLIMIT_AS` を付ける（macOS は効かないので何もしない）。値は `RUN_DIR/mem_budget.json` の `libreoffice_bytes`（または `libreoffice_mb`）があればそれ、無ければホストの全体のメモリの 15%（3GB〜4GB）。
- soffice の本数と 1 回に渡す原本の合計: 同じファイルの `libreoffice_workers`・`libreoffice_batch_mb`（旧形式の先変換が読む）。
- 空きメモリ: Linux は `/proc/meminfo` の MemAvailable、macOS は `vm_stat`。下限（全体の 1 割か 1.5GB の大きい方）を下回る間は、先読みの子と旧形式の先変換が短く待つ。
設計: docs/design/rag.md「アーム一覧」
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
from typing import Callable

from . import mem_free, substage

_log = logging.getLogger("sherpa.ingest.convert")

_GB = 1024 ** 3
_MB = 1024 ** 2
_LIMIT_FRACTION = 0.15
_LIMIT_MIN = 3 * _GB
_LIMIT_MAX = 4 * _GB
_BUDGET_MIN = 2 * _GB
_POLL_SEC = 2.0
_WAIT_MAX_SEC = 120.0
_BUDGET_FILE = "mem_budget.json"
_BATCH_DEFAULT_MB = 64
_VM_STAT_REUSE_SEC = 0.25
_VM_STAT_REUSE_FLOORS = 2                                # 使い回してよい空きの量（下限の何倍以上か）
_vm_stat_last: tuple[float, int] | None = None           # 直近の (測り始めの時刻, 空きバイト)

# soffice がメモリ不足で落ちたときに stderr に出る語
_MEMORY_MARKERS = (b"bad_alloc", b"MemoryError", b"Cannot allocate memory", b"out of memory", b"Out of memory")
# メモリの上限（RLIMIT_AS）超えで落ちたときの終了コード（SIGABRT・SIGKILL。シェル経由は 128+n）
_MEMORY_EXIT_CODES = (-6, -9, 134, 137)


def total_bytes() -> int | None:
    """ホストの全体のメモリ。取れなければ None。"""
    try:
        return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError, AttributeError):
        return None


def _vm_stat_bytes() -> int | None:
    """macOS の `vm_stat` の空き＋再利用できる分。下限の 2 倍以上あった値だけ、ごく短い間使い回す（下限に近い値・測れない結果は毎回測り直す）。"""
    global _vm_stat_last
    now, last, floor = time.monotonic(), _vm_stat_last, free_floor_bytes()
    if last and floor and now - last[0] < _VM_STAT_REUSE_SEC and last[1] >= floor * _VM_STAT_REUSE_FLOORS:
        return last[1]
    _vm_stat_last = None
    out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5).stdout
    page = re.search(r"page size of (\d+) bytes", out)
    size = int(page.group(1)) if page else 16384
    pages = 0
    for name in ("Pages free", "Pages inactive", "Pages speculative", "Pages purgeable"):
        m = re.search(rf"{name}:\s+(\d+)", out)
        if m:
            pages += int(m.group(1))
    avail = pages * size or None
    if avail is not None:
        _vm_stat_last = (now, avail)          # 期限は測り始めから数える
    return avail


def available_bytes() -> int | None:
    """OS が新しいプロセスに渡せる空きメモリ。Linux は MemAvailable、macOS は vm_stat の空き＋再利用できる分。取れなければ None。"""
    try:
        if sys.platform.startswith("linux"):
            return mem_free.meminfo_bytes("MemAvailable")
        if sys.platform == "darwin":
            return _vm_stat_bytes()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None


def _budget_number(*keys: str) -> tuple[str, float] | None:
    """`RUN_DIR/mem_budget.json` の `keys` のうち、最初に正の数が入っている項目の `(名前, 値)`。無い・読めない・不正は None。"""
    from .. import log_setup
    try:
        data = json.loads((log_setup.run_dir() / _BUDGET_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    for key in keys:
        v = data.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            return key, v
    return None


def _budget_bytes() -> int | None:
    """`RUN_DIR/mem_budget.json` の LibreOffice 1 本あたりの割り当て（バイト）。無い・読めない・不正は None。"""
    found = _budget_number("libreoffice_bytes", "libreoffice_mb")
    if found is None:
        return None
    key, v = found
    return max(_BUDGET_MIN, int(v * (1 if key == "libreoffice_bytes" else _MB)))


def soffice_workers_budget() -> int | None:
    """割り振りで同時に立ててよい soffice の本数（`libreoffice_workers`）。記録が無い・読めないときは None（本数で縛らない）。"""
    found = _budget_number("libreoffice_workers")
    return max(1, int(found[1])) if found is not None else None


def soffice_batch_bytes() -> int:
    """旧形式の先変換が 1 回の起動に渡す原本の合計の上限（バイト）。割り振りの `libreoffice_batch_mb`、無ければ 64MB。"""
    found = _budget_number("libreoffice_batch_mb")
    return int((found[1] if found is not None else _BATCH_DEFAULT_MB) * _MB)


def soffice_limit_bytes() -> int | None:
    """soffice 1 本のメモリの上限（バイト）。割り当ての記録があればそれ、無ければ全体の 15%（3GB〜4GB）。全体が分からなければ None（上限なし）。"""
    budget = _budget_bytes()
    if budget is not None:
        return budget
    total = total_bytes()
    if not total:
        return None
    return max(_LIMIT_MIN, min(_LIMIT_MAX, int(total * _LIMIT_FRACTION)))


def limit_supported() -> bool:
    """この OS で `RLIMIT_AS` が効くか。Linux だけ（macOS は設定しても効かない）。"""
    return sys.platform.startswith("linux")


def soffice_preexec() -> Callable[[], None] | None:
    """子の soffice に上限を付ける `preexec_fn`。付けない環境（macOS・全体のメモリ不明）は None。"""
    if not limit_supported():
        return None
    limit = soffice_limit_bytes()
    if not limit:
        return None

    def _apply() -> None:
        import resource
        try:
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        except (ValueError, OSError):
            pass
    return _apply


def looks_memory_exceeded(returncode: int, stderr: bytes | None) -> bool:
    """上限を付けた soffice の異常終了が、メモリの上限超えによるものか（stderr の語、または SIGABRT・SIGKILL）。"""
    if stderr and any(m in stderr for m in _MEMORY_MARKERS):
        return True
    return returncode in _MEMORY_EXIT_CODES


def free_floor_bytes() -> int | None:
    """空きメモリの下限＝回答用に残す線（全体の 1 割か 1.5GB の大きい方）。全体が分からなければ None。"""
    total = total_bytes()
    return mem_free.answer_reserve_bytes(total) if total else None


def memory_ok() -> bool:
    """空きメモリが下限以上か。測れないときは True（待たない）。"""
    floor, avail = free_floor_bytes(), available_bytes()
    return floor is None or avail is None or avail >= floor


def wait_for_free_memory(what: str) -> bool:
    """空きメモリが下限を下回っている間、2 秒ごとに見て待つ（最大 2 分）。上回った（または待たなくてよい）なら True、最大まで待っても空かなければ False。"""
    from . import background
    if memory_ok():
        return True
    floor = free_floor_bytes() or 0
    step = substage.begin("mem_wait", f"メモリの空きを待っています（{what}）")
    _log.warning("メモリの空きが少ないため待ちます（空き %d MB・下限 %d MB）: %s",
                 (available_bytes() or 0) // _MB, floor // _MB, what)
    deadline = time.monotonic() + _WAIT_MAX_SEC
    ok = False
    try:
        while True:
            time.sleep(_POLL_SEC)
            if memory_ok() or background.stop_requested():
                ok = True
                break
            if time.monotonic() >= deadline:
                break
    finally:
        step.end()
    return ok
