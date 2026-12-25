"""初回の取り込みで、MD 化が終わった文書の断片を、残りの MD 化を待たずに Infinity へ送ってキャッシュに入れる。
設計: docs/design/rag.md「5.2 埋め込み」

守ること: 文書の選別・断片・モデルの照合・送信・保存は、索引の作り直しと同じ関数を通す。索引・`live` 表・残す一覧には触れない。
守ること: 送信の枠が空いているときだけ断片を読む（MD 化を待たせず、持つ断片を `Ahead` の上限までにする）。まだ送っていない分は索引の段が送る。
守ること: 送って失敗した分は索引の段で送り直さない。接続先の障害と想定外の例外は `finish` で索引の段の失敗にする（索引を公開しない）。
"""
from __future__ import annotations

import os
import time
from collections import deque
from pathlib import Path

from .. import corpus_docs, embed_request, embedding_choice, embeddings, es_publish, worlds
from ..ingest import background
from . import base, build, checkpoints, doc_chunks, embed_ahead, embed_cache, embed_fill, embed_keep, indices, rag_chunks

_MAX_DOCS = 1000   # 読み始めていない文書を控えておく数の上限（あふれた分は索引の段が送る）


class EarlyEmbed:
    """`add` で MD 化の終わった文書を受け取り、`finish` で送った分をすべてキャッシュに入れる。途中でやめるときは `close`。"""

    def __init__(self, world: str):
        self._world = world
        self.run: build._EmbedRun | None = None   # 先に送った分の数え（送らない回は None）
        self._docs: deque = deque()
        self._chunks = None
        self._buf: list = []
        self._ahead: embed_ahead.Ahead | None = None
        self._opened = self._halted = False
        self._error: str | None = None
        self._exc: Exception | None = None

    def add(self, rp: Path, rel: str) -> None:
        """MD 化の終わった原本を 1 件受け取り、送信の枠が空いている分だけ送る。"""
        if self._halted:
            return
        if len(self._docs) < _MAX_DOCS:
            self._docs.append((rp, rel))
        self._guarded(self._feed)

    def finish(self) -> dict | None:
        """送った分の応答を待ってキャッシュに入れる。失敗していれば索引を公開しないときの結果を返し、想定外の例外はここで投げる。"""
        try:
            if self._ahead is not None:
                self._guarded(self._ahead.drain)
        finally:
            self.close()
        if self._exc is not None:
            raise self._exc
        if self.run is None:
            return None
        base._embed_log.info("es_index: MD 化と並行して埋め込みを %d 件取りました（world=%s）", self.run.embedded_total, self._world)
        failed = self.run.measure.get("destination_failed", 0)
        if self._error is None and not failed:
            return None
        error = self._error or "embedding_incomplete"
        base._embed_log.warning("es_index: MD 化と並行した埋め込みに失敗したので、索引を作らずに止めます（world=%s・%s・%d 件）",
                                self._world, error, failed)
        return build._stopped(error, self.run, **({"embed_failed": failed} if failed else {}))

    def close(self) -> None:
        """送信をやめる。未着手は取り消し、送ってしまった分の終わりを待つ。"""
        ahead, self._ahead, self._halted = self._ahead, None, True
        self._docs.clear()
        self._chunks, self._buf = None, []
        if ahead is not None:
            ahead.close()

    def _guarded(self, step) -> None:
        """停止要求とグラフの失敗はそのまま通す。ほかの失敗では送信をやめて控え、`finish` で索引の段の失敗にする。"""
        try:
            with checkpoints.watch_stop():
                step()
            return
        except (background.StopRequested, embed_request.SendCancelled):
            raise
        except embed_keep.EmbedModelMismatch:
            self._error = "embed_model_mismatch"
        except embed_fill.EmbedCacheWriteFailed:
            self._error = "embed_cache_write_failed"
        except Exception as exc:
            base._embed_log.warning("es_index: MD 化と並行した埋め込みで例外が発生しました（world=%s）", self._world, exc_info=True)
            self._exc = exc
        self.close()

    def _open(self) -> None:
        """この回で先に送ってよいかを 1 回だけ決める。公開中の索引がある回・Infinity の並列でない回・後回しの回は送らない。"""
        self._opened = True
        world = self._world
        if os.environ.get("SHERPA_DISABLE_EMBED") or embedding_choice.deferred() or embedding_choice.fill_only():
            return
        if not base.available():
            return
        if indices._index_meta_read(world) != (None, False) or embed_cache._switch_pending(world):
            return
        settings, system = base._settings(None), base._embed_system_settings_snapshot()
        ec = embeddings.cfg(settings, system_settings=system, probe=False)   # 対象の接続先と分かるまで次元を測らない
        if ec is None or embed_ahead.parallel_of(ec) <= 1:
            return
        ec, abort, _keep = es_publish.resolve_embed_target(world, settings, system)
        if ec is None or abort:
            return
        self.run, self._guard = build._EmbedRun(ec), embed_fill._EmbedGuard(world)
        self._ahead = embed_ahead.Ahead(world, self.run, self._guard, self._save, check_space=False)

    def _feed(self) -> None:
        checkpoints._stop_point()
        if not self._opened:
            self._open()
        if self._ahead is None:
            self.close()
            return
        while self._ahead.room() and not self._halted:
            text = self._next_text()
            if text is None:
                return
            self._buf.append(text)
            if len(self._buf) >= embed_fill._EMBED_FLUSH_CHUNKS:
                if self._low_space():
                    self._halted = True   # 止めるかどうかは索引の段が決める
                    return
                buf, self._buf = self._buf, []
                if self.run.refused:
                    buf = [t for t in buf if embed_cache._chunk_key(self.run.ec, t) not in self.run.refused]
                    if not buf:
                        continue
                if not self._ahead.put(buf, only_async=True):
                    self._halted = True

    def _next_text(self) -> str | None:
        """次に送る断片。受け取った文書を読み終えていれば None。"""
        while True:
            if self._chunks is None:
                if not self._docs:
                    return None
                self._chunks = self._texts(*self._docs.popleft())
            text = next(self._chunks, None)
            if text is not None:
                return text
            self._chunks = None

    def _texts(self, rp: Path, rel: str):
        """1 文書の埋め込みの対象の断片（索引の段と同じ選別・同じ切り方）。"""
        world = self._world
        with worlds.reading_staged_derived(world):
            derived = worlds.derived_rag_dir(world)
            # 分類のキャッシュは使わない（1 件ごとに DB を開き直す費用が、変換対象の分類そのものより大きい）
            docs = list(corpus_docs._iter_world_documents(
                world, include_rag=True, root=worlds.world_dir(world), files=[(rp, rel)]))
            opened = [doc_chunks._iter_doc_chunk_records(world, d, derived, rag_chunks._rag_chunk_source_exts())[0] for d in docs]
        for chunks in opened:
            for _cid, _body, text, skip in chunks or ():
                if not skip:
                    yield text

    def _low_space(self) -> bool:
        frees = (indices._es_free_bytes(), checkpoints._cache_free_bytes(self._world))
        return any(isinstance(f, int) and f < es_publish.MIN_FREE_BYTES for f in frees)

    def _save(self, buf: list, *, keys=None, cached=frozenset(), **ahead) -> bool:
        """応答をキャッシュに入れて数える。接続先の障害なら新しく送るのをやめる（送信済みのまとまりは受け取る）。"""
        run, started = self.run, time.monotonic()
        # 処理待ちの束との重複は、先に送った束だけが受け持つ。
        sending = ahead.get("ahead")
        if sending is not None:
            buf, keys = sending.texts, sending.keys
        elif not ahead.get("target") or ahead["target"][0] != embed_keep.UNCHECKED:
            return True
        vectors, _reused, embedded = embed_fill._embed_fill(
            self._world, buf, run.ec, self._guard, stop_points=True, metrics=run.measure, rebuild=True,
            keys=keys, cached=cached, **ahead)
        run.elapsed_ms += (time.monotonic() - started) * 1000
        run.calls_made = True
        run.consecutive = self._guard.consecutive
        run.embedded_total += embedded
        run.refused.difference_update(keys)
        run.refused.update(k for k, vector in zip(keys, vectors) if vector is None and k not in cached)
        self._halted = self._halted or self._guard.gave_up or bool(run.measure.get("destination_failed"))
        return True
