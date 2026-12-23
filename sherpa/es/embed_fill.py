"""断片の埋め込みを取る（キャッシュに無い分だけ送り、失敗が続いたら打ち切る）。"""
from __future__ import annotations

import time

from .. import embedding_choice
from .. import embed_request
from .. import embeddings
from . import base, checkpoints, embed_cache, embed_keep


# 埋め込みのフラッシュ単位: `_embed_fill()` の不足分をこの件数のバッチに割り、成功ごとにキャッシュ DB へ即時フラッシュする
# （保持するベクトル量を有界にし、落ちても次回 sync でキャッシュヒットして再開できる）。`index_world()` の doc グループ化バッチサイズにも兼用する
_EMBED_FLUSH_CHUNKS = 500


_EMBED_GIVE_UP_AFTER = 3   # 埋め込みのまとまりがこの回数続けて失敗したら、その処理の残りでは送り先へ問い合わせない
_EMBED_COOLDOWN_SEC = 600  # 失敗した直後の `fill_missing_vectors` は、送り先を叩き直さない時間
_embed_failed_at: dict[str, float] = {}  # 資料フォルダ ID → 直近に埋め込みのまとまりが失敗した時刻（time.monotonic）
_TEXT_FAULT_STATUSES = frozenset({400, 413, 422})  # 文そのものが受け付けられない失敗（接続先の障害に数えない）


def _destination_fault(sink: list) -> bool:
    """埋め込みの失敗が接続先の障害か（つながらない・時間切れ・5xx・429・401・403・404・応答の形・次元）。文のせいの失敗は False。"""
    f = sink[0] if sink else None
    return not (f is not None and f.kind == "http" and f.status in _TEXT_FAULT_STATUSES)


def _embed_noting(texts: list, ec, world: str, metrics: dict, olds: list | None = None) -> tuple:
    """`embeddings.embed` を呼び、`(ベクトル群, 接続先の障害か)` を返す。`olds` があれば送信ごとに同じモデルかを確かめ、違えば `EmbedModelMismatch`。"""
    sink: list = []
    sent, wrap, differed = embed_keep.checked_send(ec, olds) if olds else (ec, None, [])
    token = embeddings._failure_sink.set(sink)
    wrap_token = embed_request._send_wrap.set(wrap)
    try:
        new = embeddings.embed(texts, sent, world=world, metrics=metrics)
    finally:
        embed_request._send_wrap.reset(wrap_token)
        embeddings._failure_sink.reset(token)
    if differed:
        raise embed_keep.mismatch(world, ec)
    return new, (not new and _destination_fault(sink))


class _EmbedGuard:
    """1 回の処理（索引作り・足し直し）の中で、埋め込みの送り先が使えないときに問い合わせを打ち切る。"""

    def __init__(self, world: str):
        self.world = world
        self.consecutive = 0
        self.failed_groups = 0
        self.checked = False   # この処理の中で、今の宛先を確かめ終えたか

    @property
    def gave_up(self) -> bool:
        return self.consecutive >= _EMBED_GIVE_UP_AFTER

    def ok(self) -> None:
        self.consecutive = 0

    def failed(self) -> None:
        self.consecutive += 1
        self.failed_groups += 1
        _embed_failed_at[self.world] = time.monotonic()

    def give_up(self) -> None:
        """宛先を確かめられなかった: この処理の残りでは確かめも送りもしない。"""
        self.consecutive = max(self.consecutive, _EMBED_GIVE_UP_AFTER)
        _embed_failed_at[self.world] = time.monotonic()


def _check_target(world: str, ec, guard: _EmbedGuard | None, filled: dict, key_text: dict, need: list) -> tuple:
    """`(embed_keep.check_target の返値, 送信ごとに比べる決まった文のベクトル)`。後ろは Infinity で送る分があるときだけ（ほかは None）。"""
    verdict = None
    if guard is None or not (guard.gave_up or guard.checked):
        verdict = embed_keep.check_target(world, ec, filled, key_text)
        if guard is not None and verdict is None:
            guard.checked = True
    if ec["provider"] != "infinity" or not need or verdict == embed_keep.UNCHECKED or (guard is not None and guard.gave_up):
        return verdict, None
    olds = embed_keep.send_refs(world, ec, verdict)
    return (verdict if olds else embed_keep.UNCHECKED), olds


def _embed_fill(world: str, texts: list, ec, guard: _EmbedGuard | None = None, *,
                stop_points: bool = False, metrics: dict | None = None, rebuild: bool = False) -> tuple:
    """チャンク埋め込みを内容ハッシュでキャッシュし、未変更チャンクの再 embed（API コスト）を省く。取れなかったチャンクだけ `None` にして続ける。
    返値 `(vectors, reused, embedded)`。`vectors` は `texts` と同じ長さで、取れなかった位置が `None`（再送を使い切ったまとまり・キャッシュ書込の失敗・`guard` の打ち切り後）。重複チャンクは 1 回だけ embed し、キャッシュ済みベクトルも形状を検証する（壊れは miss）。
    `texts` は呼び出し元が有界なバッチに分けて渡す。本関数はこのバッチのキーを追加／更新するだけで、剪定は呼び出し元が 1 回だけ `_prune_embed_cache()` で行う。`ec` が None・`texts` が空なら全部 `None`。
    キャッシュ本体は SQLite KV（`_embed_cache_lookup_batch`／`_embed_cache_write_batch`）。不足分は `_EMBED_FLUSH_CHUNKS` 件単位のまとまりに割り、成功のたびに DB へ即時フラッシュする（途中で止まっても次回キャッシュヒットで続きから取る）。
    `stop_points` が真なら、まとまりごとの前に停止要求を確かめる。`rebuild`（全体の作り直し）なら、残す一覧を変えない（公開に成功した後に直す）。
    `metrics` の `destination_failed` に、接続先の障害で取れなかった文の数と、送り先を見限った後・宛先を確かめられなかった回の送らなかった文の数を足す。
    新しい分を送る前に、今の宛先が前と同じモデルかを確かめ終える（違えば `embed_keep.EmbedModelMismatch`・確かめられなければ送らない）。
    守ること: 確かめられない回・見限った後は、確かめも送りもしない。
    """
    if not ec or not texts:
        return [None] * len(texts), 0, 0
    dim = ec["dim"]
    keys = [embed_cache._chunk_key(ec, t) for t in texts]
    key_text = {}  # distinct チャンク（重複本文は 1 回だけ embed）
    for k, t in zip(keys, texts):
        key_text.setdefault(k, t)
    cache_started = time.monotonic()
    deferred = embedding_choice.deferred()
    if deferred:
        filled = embed_keep.deferred_hits(world, ec, list(key_text))
    else:
        filled = embed_cache._embed_cache_lookup_batch(world, list(key_text), dim, in_use=not rebuild)  # 形状検証済みの既存ベクトルだけ再利用
    if metrics is not None:
        metrics["bundle_count"] = metrics.get("bundle_count", 0) + len(texts)
        metrics["cache_lookup_ms"] = metrics.get("cache_lookup_ms", 0.0) + (time.monotonic() - cache_started) * 1000
    if deferred:
        return [filled.get(k) for k in keys], len(filled), 0
    need = [k for k in key_text if k not in filled]
    verdict, olds = _check_target(world, ec, guard, filled, key_text, need)
    if verdict == embed_keep.UNCHECKED:
        if guard is not None:
            guard.give_up()
        # Infinity の作り直しでは、モデルを確かめられないキャッシュの分も取れなかった数に入れる（呼び出し元が索引の作成を止める）
        lost = len(key_text) if rebuild and ec["provider"] == "infinity" else len(need)
        if metrics is not None and lost:
            metrics["destination_failed"] = metrics.get("destination_failed", 0) + lost
        return [filled.get(k) for k in keys], len(key_text) - len(need), 0
    refs = list(embed_keep.REF_TEXTS) if verdict == embed_keep.NEW and not olds else []  # 最初に取れたまとまりに混ぜて印を書く
    embedded = 0
    if need:
        total = len(need)
        n_batches = (total + _EMBED_FLUSH_CHUNKS - 1) // _EMBED_FLUSH_CHUNKS
        for bi, start in enumerate(range(0, total, _EMBED_FLUSH_CHUNKS)):
            if stop_points:
                checkpoints._stop_point()
            if guard is not None and guard.gave_up:
                if metrics is not None:
                    metrics["destination_failed"] = metrics.get("destination_failed", 0) + total - start
                break
            batch_keys = need[start:start + _EMBED_FLUSH_CHUNKS]
            api_metrics: dict = {}
            api_started = time.monotonic()
            new, fault = _embed_noting(refs + [key_text[k] for k in batch_keys], ec, world, api_metrics, olds)
            ref_vecs, new = (new[:len(refs)], new[len(refs):]) if new else ([], new)
            if fault and metrics is not None:
                metrics["destination_failed"] = metrics.get("destination_failed", 0) + len(batch_keys)
            if metrics is not None:
                metrics["api_wait_ms"] = metrics.get("api_wait_ms", 0.0) + (time.monotonic() - api_started) * 1000
                metrics["api_cumulative_ms"] = metrics.get("api_cumulative_ms", 0.0) + api_metrics.get("api_cumulative_ms", 0.0)
                metrics["api_calls"] = metrics.get("api_calls", 0) + api_metrics.get("api_calls", 0)
                if api_metrics.get("input_tokens_unavailable"):
                    metrics["input_tokens_unavailable"] = True
                if isinstance(api_metrics.get("input_tokens"), int):
                    metrics["input_tokens"] = metrics.get("input_tokens", 0) + api_metrics["input_tokens"]
            new_map = {k: embeddings.to_vector(vec) for k, vec in zip(batch_keys, new)} if new else {}
            q_map = {k: q for k, q in ((k, embeddings.quantize_vector(v)) for k, v in new_map.items()) if q is not None}
            new_map = {k: new_map[k] for k in q_map}
            if new_map:
                try:
                    embed_cache._embed_cache_write_batch(world, new_map, q_map)  # 成功したバッチだけ即座に永続化
                except OSError:
                    # DB 書込障害（ENOSPC 等）は成功扱いにしない（このまとまりは取れなかった扱い）
                    base._embed_log.warning("es_index: embed キャッシュDBの書込に失敗（world=%s・ENOSPC等）"
                                       "——このまとまりは取れなかった扱いにする", world)
                    new_map = {}
            if not new_map:
                if guard is not None:
                    guard.failed()
                continue
            if refs:
                embed_keep.write_target(world, ec, [embeddings.quantize_vector(embeddings.to_vector(v)) for v in ref_vecs])
                refs = []
            if olds and verdict == embed_keep.NEW:
                embed_keep.write_target(world, ec, olds)
                verdict = None
            filled.update(q_map)
            embedded += len(new_map)
            if guard is not None:
                guard.ok()
            if bi == 0 or bi == n_batches - 1 or (bi + 1) % 10 == 0:  # 間引いて進捗を残す
                base._embed_log.info("es_index: embed 進捗 %d/%d チャンク（world=%s）",
                                 min(start + len(batch_keys), total), total, world)
    return [filled.get(k) for k in keys], len(key_text) - len(need), embedded
