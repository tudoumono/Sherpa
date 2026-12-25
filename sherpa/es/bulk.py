"""断片の bulk 送信と、作り直した索引の詰め直し。"""
from __future__ import annotations

import contextvars
import http.client
import json
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager

from .. import embedding_choice
from .. import embeddings
from . import base, checkpoints, embed_cache, embed_keep


# bulk 送信のバッチ境界（件数とバイト数の両方。`_bulk_batches` 参照）。1 本の `_bulk` に詰めるとメモリが際限なく増えるため
_ES_BULK_BATCH_MAX_DOCS = 2000
_ES_BULK_BATCH_MAX_BYTES = 8 * 1024 * 1024
# 同時に ES へ流す `_bulk` の本数（設計: docs/design/rag.md「ES 索引の構成」）
_ES_BULK_PARALLEL = 4
_ES_COMPACT_MIN_CHUNKS = 100000     # 終わりに詰めるのは、この件数以上を入れた索引だけ
_ES_COMPACT_SETTLE_SEC = 35         # flush の後、ES が写しを捨ててよいと決めるまでの待ちの上限
_ES_COMPACT_TIMEOUT_SEC = 1800      # forcemerge の終わりを待つ上限（過ぎたら待たずに先へ進む）
_ES_COMPACT_POLL_SEC = 5
_ES_COMPACT_PROBE_TIMEOUT_SEC = 3   # 写しを捨ててよいかの照会 1 回の待ちの上限
_INT_TEXT = {n: str(n) for n in range(-128, 128)}   # `embeddings.vector_to_es_bytes` が返す値の JSON 表記
OVERLOADED = "es_overloaded"        # ES が混んでいる・メモリが足りないと断った（HTTP 429）ときの失敗の名前


class Refusals(list):
    """`watch_refusals` の中で ES が 429 で断った要求の path。"""

    def name(self, err: str) -> str:
        """失敗の名前。断られた要求があれば `OVERLOADED`（資源の不足）、なければ `err`。"""
        return OVERLOADED if self else err


@contextmanager
def watch_refusals():
    """この中で ES が 429 で断った要求を数える（`base._req` が足す・握りつぶした要求も数える）。"""
    seen = Refusals()
    token = base._refused.set(seen)
    try:
        yield seen
    finally:
        base._refused.reset(token)


def overloaded_items(res: dict) -> bool:
    """`_bulk` の応答の項目に、ES が混んでいる・メモリが足りないと断ったもの（状態 429）があるか。"""
    return any(int((next(iter(it.values()), None) or {}).get("status") or 0) == 429
               for it in res.get("items") or [] if isinstance(it, dict))


def _with_embedding(doc: str, q: list) -> str:
    """JSON にした断片の末尾へ `embedding` を足す（`json.dumps` で一緒に書いた場合と同じ文字列）。守ること: 断片は空でなく、`embedding` を持たない。"""
    return doc[:-1] + ', "embedding": [' + ", ".join([_INT_TEXT[x] for x in q]) + "]}"


def _bulk_batches(ids: list, bodies: list, vec_by_idx: dict) -> list:
    """`ids`／`bodies`（＋ `vec_by_idx` の embedding）を ES `_bulk` 用の NDJSON ペイロードへ、件数（`_ES_BULK_BATCH_MAX_DOCS`）とバイト数（`_ES_BULK_BATCH_MAX_BYTES`）の両方で有界なバッチに分割する。
    1 チャンクが上限を超えても単独バッチとして送る。返り値は各バッチの NDJSON 本文（末尾改行込み）。
    """
    out: list = []
    lines: list = []
    n_docs = 0
    n_bytes = 0
    for i, (cid, body) in enumerate(zip(ids, bodies)):
        v = vec_by_idx.get(i)  # テキスト資料（軽量テキスト枠の第 2 段）など埋め込み対象外のチャンクは None
        q = embeddings.vector_to_es_bytes(v) if v is not None else None
        if v is not None and q is None:
            body = {**body, "vector_status": "missing"}
        if q is not None and (not body or "embedding" in body):
            body, q = {**body, "embedding": q}, None
        action = json.dumps({"index": {"_id": cid}})
        doc = json.dumps(body, ensure_ascii=False)
        pair_bytes = len(action) + len(doc.encode("utf-8")) + 2  # action は ASCII だけ。+2 = 各行の改行
        if q is not None:
            n_chars = len(doc)
            doc = _with_embedding(doc, q)
            pair_bytes += len(doc) - n_chars  # 足した分は ASCII だけ
        if lines and (n_docs >= _ES_BULK_BATCH_MAX_DOCS or n_bytes + pair_bytes > _ES_BULK_BATCH_MAX_BYTES):
            out.append("\n".join(lines) + "\n")
            lines, n_docs, n_bytes = [], 0, 0
        lines.append(action)
        lines.append(doc)
        n_docs += 1
        n_bytes += pair_bytes
    if lines:
        out.append("\n".join(lines) + "\n")
    return out


_senders: dict[str, _StreamingBulkSender] = {}  # 資料フォルダ ID → 送信中の送り手（`index_world` が終わるときに飛行中の bulk を待つ）


class _StreamingBulkSender:
    """`index_world()` Pass2 が doc グループ単位で積むチャンクを、bulk 送信の境界（件数／バイト数の閾値）に達し次第 ES へ流す。
    `_ES_BULK_PARALLEL` 本までを同時に流す。`refresh=true` は最後の送信だけに付ける。最後かどうかは全 doc を処理し終えるまで分からないため、直前に確定した 1 バッチを `_pending` として 1 つだけ持ち越し（lag-by-one）、`finish()` で飛行中の bulk が全部終わるのを待ってから、最後の `_pending` を refresh 付きで送る。
    設計: docs/design/rag.md「ES 索引の構成」
    """

    def __init__(self, world: str, idx: str | None = None):
        self.world = world
        self.idx = idx or base._index(world)  # 送り先＝作成中の物理索引（付け替え前なので検索は古い索引のまま）
        self._pending: str | None = None
        self._pool = ThreadPoolExecutor(max_workers=_ES_BULK_PARALLEL, thread_name_prefix="es-bulk")
        self._inflight: set = set()
        self._lock = threading.Lock()
        self.failed = False
        self.error: str | None = None
        self.deferred_reused = 0
        self.with_vectors = 0
        self.missing = 0  # ベクトル無し（`vector_status: missing`）で入れたチャンクの数
        _senders[world] = self

    def _send(self, payload: str, refresh: bool) -> bool:
        path = f"/{self.idx}/_bulk" + ("?refresh=true" if refresh else "")
        try:
            # 同時に送る本数だけ ES の中で待たされるので、1 本の待ちの上限もその分延ばす
            res = base._req("POST", path, payload, ndjson=True, timeout=base._TIMEOUT * _ES_BULK_PARALLEL)
        except Exception as e:
            # 途中バッチの失敗は呼び出し元が作りかけの索引を捨てる（全部か無しか。付け替え前なので古い索引は残る）
            # 失敗後は `failed` で以降の送信を止めるので、原因の行は 1 つの送り手につき 1 回だけ出る
            with self._lock:
                first = not self.failed
                self._fail(OVERLOADED if base.overloaded(e) else "bulk_failed")
            if first:
                base._log.warning("ES への登録に失敗しました（作りかけの索引は捨てます）: world=%s 原因=%s: %s",
                             self.world, e.__class__.__name__, " ".join(str(e).split())[:200])
            return False
        if res.get("errors"):  # item-level の失敗（HTTP 200 でも起きる）
            refused = overloaded_items(res)
            if refused:
                base.note_refused(path)
            with self._lock:
                self._fail(OVERLOADED if refused else "bulk_errors")
            return False
        return True

    def _fail(self, error: str) -> None:
        """失敗を記録する（`_lock` の中で呼ぶ）。守ること: 先に入った `OVERLOADED`（資源の不足）をほかの失敗で上書きしない。"""
        self.failed = True
        if self.error != OVERLOADED:
            self.error = error

    def _submit(self, payload: str) -> bool:
        """refresh 無しの 1 バッチを送る。飛行中が上限なら 1 本終わるまで待つ。"""
        while len(self._inflight) >= _ES_BULK_PARALLEL:
            _, self._inflight = wait(self._inflight, return_when=FIRST_COMPLETED)
        if self.failed:
            return False
        self._inflight.add(self._pool.submit(contextvars.copy_context().run, self._send, payload, False))   # 見張り（`watch_refusals`）をスレッドへ引き継ぐ
        return True

    def drain(self) -> bool:
        """飛行中の bulk が全部終わるのを待つ。ここまでに失敗が無ければ True。"""
        wait(self._inflight)
        self._inflight = set()
        return not self.failed

    def close(self) -> None:
        """飛行中の bulk を待ち、送り手を片づける。作りかけの索引を消す前に必ず呼ぶ。"""
        self.drain()
        self._pool.shutdown(wait=True)
        if _senders.get(self.world) is self:
            del _senders[self.world]

    def send_group(self, ids: list, bodies: list, vec_by_idx: dict) -> bool:
        """1 グループ分（`_EMBED_FLUSH_CHUNKS` 件程度に有界）を bulk 用サブバッチへ分割し、持ち越し済みの前グループ分（refresh なし）→ このグループの内部境界（最後の 1 つ以外）の順で送る。このグループの最後のサブバッチは新たな `_pending` として持ち越す。"""
        if self.failed or not ids:
            return not self.failed
        batches = _bulk_batches(ids, bodies, vec_by_idx)
        if not batches:
            return True
        if self._pending is not None:
            if not self._submit(self._pending):
                return False
            self._pending = None
        for payload in batches[:-1]:
            if not self._submit(payload):
                return False
        self._pending = batches[-1]
        return not self.failed

    def finish(self) -> bool:
        """飛行中の bulk を待ち、最後に残った持ち越し分を refresh 付きで送る（何も送っていなければ no-op）。"""
        if not self.drain():
            return False
        if self._pending is not None:
            ok = self._send(self._pending, refresh=True)
            self._pending = None
            return ok
        return True


def _close_sender(world: str) -> None:
    sender = _senders.get(world)
    if sender is not None:
        sender.close()


def _flush_doc_group(sender: _StreamingBulkSender, world: str, ids: list, bodies: list,
                     texts: list, no_embed: list, ec, embed_feature_applies: bool) -> bool:
    """Pass2 の 1 グループ（doc 数件・チャンク `_EMBED_FLUSH_CHUNKS` 件程度に有界）を、必要なら埋め込みキャッシュから embedding を引いて bulk 送信する（`sender.send_group` へ委譲）。
    キャッシュ参照は `embed_feature_applies` が真の時だけ。キャッシュに無い（Pass1 で取れなかった）埋め込み対象チャンクは、ベクトル無し・`vector_status: "missing"` で入れる（`fill_missing_vectors` が後から足す）。
    送る前に停止要求とディスクの空きを確かめる（止まったら呼び出し元の `index_world` が作りかけの索引を捨てる）。
    """
    checkpoints._stop_point()
    checkpoints._space_point(world)
    vec_by_idx: dict = {}
    if embed_feature_applies:
        embed_positions = [i for i, skip in enumerate(no_embed) if not skip]
        if embed_positions:
            keys = [embed_cache._chunk_key(ec, texts[i]) for i in embed_positions]
            if embedding_choice.deferred():
                hit = embed_keep.deferred_hits(world, ec, keys)
                sender.deferred_reused += len(hit)
            else:
                hit = embed_cache._embed_cache_lookup_batch(world, keys, ec["dim"])
            for i, k in zip(embed_positions, keys):
                v = hit.get(k)
                if v is None:
                    bodies[i] = {**bodies[i], "vector_status": "missing"}
                    sender.missing += 1
                else:
                    vec_by_idx[i] = v
    sender.with_vectors += len(vec_by_idx)
    return sender.send_group(ids, bodies, vec_by_idx)


def _copies_droppable(idx: str, timeout: float) -> bool:
    """全 primary で、commit と全 retention lease が最後の書き込みまで進んだか（マージで写しを捨てられる）。
    守ること: シャードの失敗・空・想定外の型は True にしない（欠けた項目は例外で呼び出し元へ）。
    """
    stats = base._req("GET", f"/{idx}/_stats/segments?level=shards", timeout=timeout)
    failed = stats["_shards"]["failed"]
    if type(failed) is not int or failed != 0:
        return False
    shards = stats["indices"][idx]["shards"]
    for copies in shards.values():
        primaries = [c for c in copies if c["routing"]["primary"] is True]
        if len(primaries) != 1:
            return False
        shard = primaries[0]
        last = shard["seq_no"]["max_seq_no"]
        committed = shard["commit"]["user_data"]["local_checkpoint"]
        retained = [lease["retaining_seq_no"] for lease in shard["retention_leases"]["leases"]]
        if not retained or not isinstance(committed, str) or any(type(n) is not int for n in (last, *retained)):
            return False
        if int(committed) < last or min(retained) <= last:
            return False
    return bool(shards)


def _compact_building(world: str, idx: str) -> None:
    """作りかけの物理索引を詰める（ベクトルの写しを捨てたセグメントへ畳み直す）。失敗・時間切れは WARNING 1 行で先へ進む（取り込みは失敗にしない）。
    停止要求は待ちの間も確かめる（`StopRequested` は呼び出し元へ通す）。
    """
    # ① flush ② ES が写しを捨ててよいと決めるまで待つ（確かめられたら早く抜ける） ③ セグメントを半分に畳む forcemerge を投げ、終わりを待つ
    try:
        base._req("POST", f"/{idx}/_flush")
    except Exception as e:
        base._log.warning("es_index: 索引を詰める前の flush に失敗しました（詰めずに続けます）: world=%s 原因=%s", world, e.__class__.__name__)
        return
    until = time.monotonic() + _ES_COMPACT_SETTLE_SEC
    probe_at = time.monotonic() + _ES_COMPACT_POLL_SEC
    while time.monotonic() < until:
        checkpoints._stop_point()
        if time.monotonic() >= probe_at:
            try:
                if _copies_droppable(idx, min(_ES_COMPACT_PROBE_TIMEOUT_SEC, until - time.monotonic())):
                    break
                probe_at = time.monotonic() + _ES_COMPACT_POLL_SEC
            except (OSError, http.client.HTTPException, KeyError, ValueError, TypeError, AttributeError) as exc:
                base._log.debug("es_index: 圧縮前の状態を未確認 world=%s 原因=%s", world, type(exc).__name__)
                probe_at = until    # 確かめられなければ照会をやめ、上限まで待つ
        time.sleep(min(1.0, max(0.0, until - time.monotonic())))
    checkpoints._stop_point()
    try:
        stats = base._req("GET", f"/{idx}/_stats/segments")["indices"]
        n = sum(v["primaries"]["segments"]["count"] for v in stats.values())
        if n < 2:
            return
        task = base._req("POST", f"/{idx}/_forcemerge?max_num_segments={n // 2}&wait_for_completion=false").get("task")
    except Exception as e:
        base._log.warning("es_index: 索引を詰められませんでした（詰めずに続けます）: world=%s 原因=%s", world, e.__class__.__name__)
        return
    deadline = time.monotonic() + _ES_COMPACT_TIMEOUT_SEC
    while task:
        checkpoints._stop_point()
        try:
            res = base._req("GET", f"/_tasks/{task}")
        except Exception as e:
            base._log.warning("es_index: 索引を詰める処理の終わりを確かめられませんでした（待たずに続けます）: world=%s 原因=%s",
                         world, e.__class__.__name__)
            return
        if res.get("completed"):
            if res.get("error"):
                base._log.warning("es_index: 索引を詰める処理が失敗しました（詰めずに続けます）: world=%s", world)
            return
        if time.monotonic() >= deadline:
            base._log.warning("es_index: 索引を詰める処理が %d 秒で終わりませんでした（待たずに続けます）: world=%s",
                         _ES_COMPACT_TIMEOUT_SEC, world)
            return
        time.sleep(_ES_COMPACT_POLL_SEC)
