"""区切りごとの確かめ（止める要求・ES の空き）。"""
from __future__ import annotations

import shutil

from .. import es_publish, worlds
from ..ingest import substage
from . import base, indices


_LOW_FREE_WARN_BYTES = 5 * 1024 ** 3  # 作り直しの途中で ES の空きがこれを切ったら WARNING を 1 回だけ出す


def _free_space_note(world: str):
    """作り直しの途中のログに添える ES の空き（`substage.begin` の `note`）。空きが `_LOW_FREE_WARN_BYTES` を切ったら WARNING を 1 回だけ出す（止めない）。"""
    warned = False

    def note() -> str:
        nonlocal warned
        free = indices._es_free_bytes()
        if free is None:
            return ""
        if free < _LOW_FREE_WARN_BYTES and not warned:
            warned = True
            base._log.warning("es_index: 作り直しの途中で ES の空きが 5GB を切りました（取り込みは続けます）: world=%s・空き %.1f GB",
                         world, free / 1024 ** 3)
        return f"ES の空き {free / 1024 ** 3:.1f} GB"

    return note


def _stop_point() -> None:
    """区切りで停止要求を確かめる（背景実行のスレッド以外では何もしない）。"""
    from ..ingest import background
    background.raise_if_stop_requested()


def _cache_free_bytes(world: str) -> int | None:
    """埋め込みキャッシュの置き場（まだ無ければ最も近い親）の空き。取れなければ None。"""
    try:
        d = worlds.semantic_dir(world)
        while not d.exists() and d != d.parent:
            d = d.parent
        return shutil.disk_usage(d).free
    except OSError:
        return None


def _stop_low(world: str, free: int) -> None:
    """空きの不足で止める（`background.LowDiskStop`）。取り込みの「いまの作業」とログに出す。"""
    from ..ingest import background
    msg = background.low_disk_message(free)
    substage.begin("low_disk", msg, logger=base._embed_log)
    base._log.warning("es_index: %s: world=%s", msg, world)
    raise background.LowDiskStop(free)


def _space_point(world: str) -> None:
    """作り直し・入れ替えの区切りで、ES のデータ置き場と埋め込みキャッシュの置き場の空きを確かめる（背景実行のスレッド以外では何もしない）。
    どちらかが `es_publish.MIN_FREE_BYTES` を切っていれば `background.LowDiskStop`（停止要求と同じ止め方）。空きを取れないときは止めない。
    """
    from ..ingest import background
    if not (background.in_run() or background.in_followup()):
        return
    frees = [indices._es_free_bytes(), _cache_free_bytes(world)]
    low = min((f for f in frees if isinstance(f, int)), default=None)
    if low is not None and low < es_publish.MIN_FREE_BYTES:
        _stop_low(world, low)


def _replace_space_point(world: str, size: int | None, *, embedding: bool, extra: int = 0) -> str | None:
    """文書の入れ替えで、公開中の索引（大きさ `size`）を複製する前の確かめ。前の回の残りを片付けた後に呼ぶ。取れない値は見ない。
    取り込みの run の中は、ES の空きが複製と差分に要る量（`es_publish.space_need` の 1 倍に入れ替える分の見込み `extra` を足したもの）に、
    埋め込みを使うときは埋め込みキャッシュの置き場の空きが `es_publish.MIN_FREE_BYTES` に満たなければ `background.LowDiskStop`。
    run の外は ES の空きが `size` に満たないときだけ `"insufficient_space"`。
    """
    from ..ingest import background
    es_free = indices._es_free_bytes()
    if not (background.in_run() or background.in_followup()):
        return "insufficient_space" if es_free is not None and size is not None and es_free < size else None
    if es_free is not None and size is not None and es_free < es_publish.space_need(size, size + extra, copies=1):
        _stop_low(world, es_free)
    cache_free = _cache_free_bytes(world) if embedding else None
    if cache_free is not None and cache_free < es_publish.MIN_FREE_BYTES:
        _stop_low(world, cache_free)
    return None
