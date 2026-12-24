"""区切りごとの確かめ（止める要求・ES の空き）。"""
from __future__ import annotations

import shutil
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar

from .. import embed_request, es_publish, worlds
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


class GraphWriteFailed(embed_request.SendCancelled):
    """並行するグラフ書き込みが失敗し、索引を公開できない。"""


_graph_job: ContextVar[Future[Exception | None] | None] = ContextVar("es_graph_job", default=None)


@contextmanager
def watch_graph(job: Future[Exception | None]):
    """同じ取り込みの非公開索引だけをグラフ書き込みの失敗で止める。"""
    token = _graph_job.set(job)
    send_token = embed_request._send_check.set(_check_graph)
    try:
        yield
    finally:
        embed_request._send_check.reset(send_token)
        _graph_job.reset(token)


def _stop_point() -> None:
    """区切りで停止要求と並行するグラフ書き込みの失敗を確かめる。"""
    from ..ingest import background
    background.raise_if_stop_requested()
    _check_graph()


@contextmanager
def watch_stop():
    """この中の埋め込みの送信（モデルの照合を含む）では、送る直前にこの run の停止要求も確かめる。取り込みのスレッドで入り、contextvars で送信のスレッドへ渡る。
    停止要求のとき、送る直前ではどのスレッドでも `SendCancelled`（送信の失敗として再送・計量されない）。取り込みのスレッドがここを出るときに `StopRequested` へ替える。"""
    from ..ingest import background
    before, stop = embed_request._send_check.get(), background.stop_signal()
    if stop is None:
        yield
        return

    def check() -> None:
        if stop.is_set():
            raise embed_request.SendCancelled
        if before is not None:
            before()

    token = embed_request._send_check.set(check)
    try:
        yield
    except embed_request.SendCancelled:
        background.raise_if_stop_requested()
        raise
    finally:
        embed_request._send_check.reset(token)


def _check_graph() -> None:
    job = _graph_job.get()
    if job is not None and job.done() and (job.exception() is not None or job.result() is not None):
        raise GraphWriteFailed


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
