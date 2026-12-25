"""Infinity の作り直しとベクトルの足し直しで、前のまとまりの応答を待つ間に、後ろのまとまりを同じ並列の上限の中で先に送る。
設計: docs/design/rag.md「5.2 埋め込み」

守ること: ワーカーは送信だけを行う。キャッシュの読み書き・モデルの照合の結果の判断・計量・見限りは、呼び出し元のスレッドがまとまりの順に行う。
"""
from __future__ import annotations

import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor

from .. import embeddings
from ..publication import binding, cache
from . import checkpoints, embed_cache, embed_fill, embed_keep

_MIN_GROUPS = 4  # 処理待ちにしてよいまとまりの数の下限（先頭を含む）


def parallel_of(ec: dict) -> int:
    """先読みに使う並列の数。Infinity 以外は 1（先読みしない）。"""
    return ec.get("parallel", 1) if ec["provider"] == "infinity" else 1


def _group_limit(ec: dict, parallel: int) -> int:
    """処理待ちにしてよいまとまりの数。先頭が塞がっても、残りだけで送信枠を 1 回は埋められる数にする。"""
    in_flight = parallel * ec.get("batch", embeddings._BATCH)
    return max(_MIN_GROUPS, -(-in_flight // embed_fill._EMBED_FLUSH_CHUNKS) + 1)


class Ahead:
    """`put` したまとまりを、順に `process(文の束, **_embed_fill へ渡す分)` で処理する。Infinity 以外と並列 1 では、受け取るたびにそのまま処理する。
    守ること: 送る前に、停止要求・空き・今の宛先のモデルを確かめる。新しい宛先の印は、先頭から順に処理して最初に取れたときに書く。
    空きで止めない処理（足し直し）は `check_space` を偽にする。
    """

    def __init__(self, world: str, run, guard, process, *, check_space: bool = True):
        self._world, self._run, self._guard, self._process, self._check_space = world, run, guard, process, check_space
        parallel = parallel_of(run.ec)
        self._pool = ThreadPoolExecutor(max_workers=parallel, thread_name_prefix="embed-ahead") if parallel > 1 else None
        self._limit = _group_limit(run.ec, parallel)
        self._resume_refs = None
        self._waiting: deque = deque()   # (文の束, 鍵の列か None, キャッシュにある鍵, 先に送った分か None, 先に済ませた宛先の確かめか None)

    def put(self, buf: list, *, only_async: bool = False) -> bool:
        """まとまりを受け取る。処理が失敗したとき、または only_async で同期処理が必要なら False。only_async では、送る分の無いまとまりは何もせずに済ませる。"""
        ready, keys, cached = self._pool is not None and not self._guard.gave_up, None, frozenset()
        if ready:
            checkpoints._stop_point()
            if self._check_space:
                checkpoints._space_point(self._world)
            keys, cached, lacking = self._look(buf, only_async)
            ready = lacking is not None   # None なら、下で処理待ちを全部終えてからこのまとまりを処理する（照合と先読みを重ねない）
        if only_async and not ready:
            return False
        if only_async and not lacking:
            return True
        self._waiting.append((buf, keys, cached, *(self._start(lacking) if ready else (None, None))))
        while self._waiting and (not ready or len(self._waiting) >= self._limit or self._head_done()):
            if not self._take():
                return False
        return True

    def room(self) -> bool:
        """応答のそろった先頭を処理し、次の `put` が応答待ちにならない空きがあるか。"""
        while self._waiting and self._head_done():
            self._take()
        return len(self._waiting) + 1 < self._limit

    def drain(self) -> bool:
        """残りを全部処理する。処理が失敗を返したら False。"""
        while self._waiting:
            if not self._take():
                return False
        return True

    def close(self) -> None:
        """途中で止まったときの後始末。未着手の送信を取り消し、送ってしまった分の終わりを待つ。"""
        if self._pool is None:
            return
        self._pool.shutdown(wait=True, cancel_futures=True)
        while self._waiting:
            *_group, sending, _target = self._waiting.popleft()
            if sending is not None:
                sending.discard(self._run.measure)

    def _head_done(self) -> bool:
        *_group, sending, _target = self._waiting[0]
        return sending is None or sending.done()

    def _take(self) -> bool:
        buf, keys, cached, sending, target = self._waiting.popleft()
        try:
            return self._process(buf, **({} if self._pool is None else {
                "pool": self._pool, "ahead": sending, "target": target, "keys": keys, "cached": cached}))
        finally:
            if sending is not None:
                sending.discard(self._run.measure)

    def _look(self, buf: list, only_async: bool = False) -> tuple:
        """`(鍵の列, キャッシュにある鍵, キャッシュにも処理待ちのまとまりにも無い文 {鍵: 文})`。
        宛先の印が確定する前に、別の側からの複製かキャッシュの照合が要りうるまとまりは、最後が None（先に送らない）。
        only_async では、保存した印があれば、自分の側のキャッシュに無い文だけを返す（送る前に `_start` がその印と比べる）。
        守ること: 印が確定する前に当たった鍵と、処理待ちと重なる鍵は「ある」に入れない（まとまりを処理するときに引き直す）。ベクトルは持ち越さない。"""
        ec, checked, started = self._run.ec, self._guard.checked, time.monotonic()
        keys = [embed_cache._chunk_key(ec, text) for text in buf]
        if not checked and cache._source(self._world, binding.current(self._world)):
            return keys, frozenset(), None
        waiting = {k for *_group, sending, _target in self._waiting if sending is not None for k in sending.keys}
        key_text = {k: t for k, t in zip(keys, buf) if k not in waiting}
        hits = embed_cache._embed_cache_lookup_batch(self._world, list(key_text), ec["dim"])
        spent = (time.monotonic() - started) * 1000
        self._run.measure["cache_lookup_ms"] = self._run.measure.get("cache_lookup_ms", 0.0) + spent
        self._run.elapsed_ms += spent
        if hits and not checked:
            if only_async and not self._resume_refs:
                self._resume_refs = embed_keep.send_refs(self._world, ec, None)
            if not self._resume_refs:
                return keys, frozenset(), None
        return keys, frozenset(hits if checked else ()), {k: t for k, t in key_text.items() if k not in hits}

    def _start(self, key_text: dict) -> tuple:
        """`_look` が見つけた、無い文を送り始める。返値 `(送った分か None, ここで宛先を確かめたなら _check_target の返値)`。"""
        ec, guard, started = self._run.ec, self._guard, time.monotonic()
        first, need = not guard.checked and not guard.olds, list(key_text)
        if first and self._resume_refs:
            # 再開時に読めた印で照合する。再読失敗で新規扱いにしない。
            verdict = embed_keep._compare(self._world, ec, [], self._resume_refs)
            if verdict is not None:
                return None, (verdict, None)
            guard.checked, guard.olds = True, self._resume_refs
        target = (None, guard.olds) if guard.olds else embed_fill._check_target(self._world, ec, guard, {}, key_text, need)
        self._run.elapsed_ms += (time.monotonic() - started) * 1000
        sending = None
        if need and target[1]:
            checkpoints._stop_point()   # 宛先を確かめている間の停止要求で、本文を送らない
            sending = embed_fill._Sending(list(key_text.values()), ec, self._world, target[1], self._pool, need)
        return sending, (target if first else None)
