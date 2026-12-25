"""資料フォルダ全体の索引の作り直し（`index_world`）。"""
from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import closing, nullcontext
from dataclasses import dataclass, field
from functools import partial

from .. import embedding_choice
from .. import corpus_docs, embeddings, worlds
from ..ingest import importance, substage
from .. import es_publish
from ..store.replace_rows import ReplaceRow
from ..es_publish import activate_index as _activate_index
from ..es_publish import discard_building as _discard_building
from ..es_publish import drop_stale_physicals as _drop_stale_physicals
from ..es_publish import rebuild_space_shortfall as _rebuild_space_shortfall
from ..store import es_marks
from . import base, indices, checkpoints, freshness, embed_cache, embed_fill, embed_keep, rag_chunks, doc_chunks, bulk, doc_feed, doc_marks
from . import embed_ahead

# 埋め込みの途中で索引を作り始めるのは、この件数がキャッシュに入ってから（送り手は最後の 1 本を持ち越すので、2 まとまり目から送れる）。
# 守ること: これより小さい作り直しは、埋め込みが全部終わってから索引を作る
_OVERLAP_MIN_CHUNKS = 1000


def index_world(world: str, settings: dict | None = None, content_sig: str | None = None,
                progress: Callable[[int, int], None] | None = None, *, row: ReplaceRow) -> dict:
    """資料フォルダを再索引する（新しい物理索引を作って全件入れ、エイリアスを付け替える）。埋め込み設定があればベクトルも付与する（kNN 用）。
    - 作り直しの間もエイリアスは古い索引を指し続け、検索は途切れない。途中の失敗・停止要求では作りかけの物理索引だけを消し、古い索引（とそのメタ）には触れない。
      ES の空きが作り直しに要る量（`es_publish.space_need`）に満たなければ、古い索引に触れず作り直しを止める（`_rebuild_space_shortfall`・`error: insufficient_space` と足りない量。取り込みの実行中は `LowDiskStop`）。
      付け替えの応答が届かず効いたか確かめられないときは、新旧どちらも消さず `error: alias_swap_unknown` で返す（次回の作り直しの前の掃除が、エイリアスの指していない側を消す）。
    - 埋め込みが文そのもののせいで取れない（400 など）チャンクと、公開中の索引がベクトルを持たないときに取れなかったチャンクは、ベクトル無し・`vector_status: "missing"` で入れる（件数は戻り値の `vectors_missing`・`fill_missing_vectors` が後から足す）。
      公開中の索引がベクトルを持ち、接続先の障害で 1 件でも取れなかったときは、キャッシュの整理も公開もせずに打ち切る（`embedding_incomplete`）。キャッシュの分が今の宛先と違うモデルなら打ち切る（`embed_model_mismatch`）。
      埋め込みを選んだクラウドが設定の段階で解決できないときも、何も変えずに打ち切る（`embedding_cloud_unavailable`）。
    - `content_sig`＝索引時のフォルダ署名（`_meta` に保存・古い索引の検知に使う）。埋め込みは内容ハッシュキャッシュ（`_embed_fill`）経由で未変更チャンクの再 embed を省く。
    - Office／PDF（`{rel}.rag_chunks.jsonl` を持つ）はレコード単位チャンク、それ以外（テキスト資料、rag_chunks が無い／検証に失敗した Office／PDF）は 40 行チャンク。rag_chunks があるのに使えなかった文書と本文が空白のみの文書（reason="empty_text"）は、戻り値の `rag_degraded`（件数）・`rag_degraded_docs`（内訳）・`rag_degraded_by_reason`（理由別の件数）で報告する。本文を読めず索引から外した文書は reason="text_read_failed"。
      ベクトルを持つチャンクが 1 件も無い索引になったときは `embed_degraded=True`（取り込みの状態へ出す）。日本語アナライザを作れないときは標準へ切り替えず `error: analyzer_unavailable` で止める。
    - ソース（`branch=="source"` の登録コードと、軽量テキスト枠の第 1 段の汎用コード）は索引に入れない（`_is_source_doc`・探すのは ripgrep_search）。軽量テキスト枠の第 2 段（csv・log などのテキスト資料）は索引に入れるが、埋め込みはしない（BM25 のみ）。索引の `_meta.source_excluded` に印を残し、印の無い旧索引は `needs_reindex` が張り直す。
    - ベクトルを持つ索引は、`_ES_COMPACT_MIN_CHUNKS` 件以上入れたら Pass2 の終わり（付け替えの前）に詰める（`_compact_building`・失敗・時間切れでも取り込みは続ける）。
      取り込みの途中では詰めない・refresh しない（forcemerge も refresh も、その後のマージで置き換わった古いセグメントを次の refresh まで残させる）。
    - bulk 送信は `_bulk_batches()` で件数・バイト数ともに有界なバッチへ分割し、`refresh=true` は最後のバッチだけに付ける。途中のバッチが失敗したら作りかけの索引を捨てて error を返す（全部か無しか）。
    - 2 パス構成（メモリを資料フォルダの規模に比例させない）:
      - Pass1（埋め込みのみ）: `_iter_doc_chunk_records()` でチャンクを 1 件ずつ受け取り、embed 対象テキストを `_EMBED_FLUSH_CHUNKS` 件程度に束ねて `_embed_fill()` を呼ぶ。生きている鍵はキャッシュ DB の `live` 表へ溜める。
      - Pass2（bulk 送信）: 同じ `docs` をもう一度走査して id／body／text を 1 件ずつ受け取り、`_EMBED_FLUSH_CHUNKS` 件程度のグループに束ね、対象チャンクだけキャッシュから embedding を引いて `_StreamingBulkSender` で新しい物理索引へ流す。
      キャッシュの剪定（現存チャンクと残す一覧だけへ縮める）は Pass1 直後に `_prune_embed_cache()` で 1 回だけ行う。
      - Infinity で並列 2 以上なら、Pass1 の途中で索引を作り、キャッシュに入った分まで Pass2 を先に進める（`_Writer.advance`）。Pass1 が組み立てた断片は、上限の中で Pass2 へ渡す（`doc_feed.DocFeed`）。
    - 区切りで停止要求を確かめる（Pass1 の `_EMBED_FLUSH_CHUNKS` 件ごと・Pass2 の bulk ごと）。止まったときは作りかけの物理索引を消して `background.StopRequested` を投げる（マーカーと `content_sig` は確定しない＝次の取り込みで作り直す。埋め込みはキャッシュ済みの分を飛ばして続きから取る）。
    - `progress`（省略可）: Pass1 は文書 1 件処理するたび、Pass2 は文書グループを flush するたびに `progress(done_docs, total_docs)` を呼ぶ（`total_docs` は `docs` の長さ）。Pass2 開始時に `progress(0, total_docs)` を 1 回呼ぶ。Pass2 の `done_docs` は対象外（チャンク 0 件）の文書も 1 件に数えるので、`indexed` とは別の目盛り。Pass1→Pass2 の切替で一度小さく戻るため、単調増加を前提にしない。呼び出しの間引きは呼び出し元の責務。
    - 付け替えた後に、公開した索引の ES の部分更新の控え（文書ごとの中身の印・`store.es_marks`）を丸ごと書く。
    設計: docs/design/rag.md「ES 索引の構成」・「ES の部分更新」
    """
    res, held = build_index(world, settings, content_sig, progress, row=row)
    return res if held is None else held.finish()


@dataclass
class Held:
    """作り終えて確かめ、まだ別名を付け替えていない物理索引。`finish` が付け替えて結果を返し、`discard` が捨てる。"""
    world: str
    new_idx: str | None
    finish: Callable[[], dict]

    def discard(self) -> None:
        """付け替えずに捨てる（別名の指す先・確かめられない索引は消さない）。"""
        if self.new_idx is not None:
            indices._building[self.world] = self.new_idx
            _discard_building(self.world)


def build_index(world: str, settings: dict | None = None, content_sig: str | None = None,
                progress: Callable[[int, int], None] | None = None, *, row: ReplaceRow,
                early: _EmbedRun | None = None) -> tuple[dict | None, Held | None]:
    """`index_world` の付け替えの前まで（新しい物理索引を作って全件入れ、確かめて鮮度署名を刻む）。
    `(None, 付け替えを待つ索引)` か、付け替えるものが無い・失敗したときの `(結果, None)` を返す。`early` は先に送った分の数え（`embed_early`）。
    設計: docs/design/data.md「全体の取り込みの段の順と公開の窓」
    """
    indices._building.pop(world, None)
    try:
        res, held = _index_world(world, settings, content_sig, progress, row, early)
        if held is None and world in indices._building:  # 埋め込みと重ねて作った索引を残したまま打ち切った
            bulk._close_sender(world)
            _discard_building(world)
        return res, held
    except BaseException:  # 停止要求（StopRequested）・想定外の例外: 作りかけの物理索引を残さない
        bulk._close_sender(world)
        _discard_building(world)
        raise
    finally:
        bulk._close_sender(world)
        indices._building.pop(world, None)
        substage.end()                       # 早く抜けても小さな段を残さない（「まだ動いています」を出し続けない）


@dataclass
class _EmbedRun:
    """作り直し 1 回ぶんの埋め込みの数え（Pass1 で溜め、結果の `embed_metrics` に出す）。"""
    ec: dict | None
    had_eligible: bool = False
    eligible_chunks: int = 0
    reused_total: int = 0
    embedded_total: int = 0
    elapsed_ms: float = 0.0      # `_embed_fill()` 呼び出しの合計所要時間
    calls_made: bool = False     # 0（呼んだが瞬時）と未計測（一度も呼んでいない）を区別する
    measure: dict = field(default_factory=dict)
    distinct_inputs: int | None = None
    saved: int = 0               # 先頭から続けて全部キャッシュに入った、埋め込みの対象の断片の数
    complete: bool = True        # ここまでに取れなかった断片が無いか（偽になったら `saved` を増やさない）
    embed_done: bool = False     # Pass1 とその確かめが終わったか
    consecutive: int = 0   # 先行送信の最後の連続失敗数
    carried: int = 0             # 先に送って `embedded_total` に数えた分のうち、Pass1 がまだキャッシュから拾っていない数
    refused: set = field(default_factory=set)   # 先に送って、文そのもののせいで取れなかったキー（Pass1 では送り直さない）

    def __post_init__(self) -> None:
        self.distinct_inputs = 0 if self.ec is None else None

    def carry(self, early: _EmbedRun) -> None:
        """MD 化と並行して先に送った分の数え（`embed_early`）を引き継ぐ。断片の数は Pass1 が全部数え直す。"""
        self.embedded_total = self.carried = early.embedded_total
        self.elapsed_ms, self.calls_made, self.refused = early.elapsed_ms, early.calls_made, early.refused
        self.measure = {k: v for k, v in early.measure.items() if k != "bundle_count"}

    def add_reused(self, reused: int) -> None:
        """キャッシュから拾った数を足す。先に送った分は新しく取った数に入っているので、再利用に数えない。"""
        own = min(reused, self.carried)
        self.carried -= own
        self.reused_total += reused - own

    def may_send(self, eligible: int) -> bool:
        """先頭から `eligible` 件目までの埋め込みの対象を、ES へ送ってよいか。"""
        return self.embed_done or eligible <= self.saved

    def metrics(self, reason: str | None = None) -> dict:
        if self.ec is None:
            return {"available": False, "unavailable_reason": "embedding_disabled",
                    "bundle_count": 0, "distinct_inputs": 0, "new": 0,
                    "new_input_tokens": 0, "api_calls": 0, "api_cumulative_ms": 0,
                    "wall_ms": {"api_wait": 0, "cache_lookup": 0, "other": 0, "total": 0},
                    "reused": {"total": 0, "unchanged": None, "same_text_other_path": None,
                               "unavailable_reason": "embedding_disabled"}}
        total = round(self.elapsed_ms)
        cache = min(total, round(self.measure.get("cache_lookup_ms", 0.0)))
        api_wait = min(total - cache, round(self.measure.get("api_wait_ms", 0.0)))
        token_unknown = bool(self.measure.get("input_tokens_unavailable"))
        out = {"available": True,
                "bundle_count": int(self.measure.get("bundle_count", 0)),
                "distinct_inputs": self.distinct_inputs,
                "new": self.embedded_total,
                "new_input_tokens": (None if token_unknown else int(self.measure.get("input_tokens", 0))),
                **({"new_input_tokens_unavailable_reason": "provider_usage_unavailable"} if token_unknown else {}),
                "api_calls": int(self.measure.get("api_calls", 0)),
                "api_cumulative_ms": round(self.measure.get("api_cumulative_ms", 0.0)),
                "wall_ms": {"api_wait": api_wait, "cache_lookup": cache,
                            "other": total - api_wait - cache, "total": total},
                "reused": {"total": self.reused_total, "unchanged": None,
                           "same_text_other_path": None,
                           "unavailable_reason": "embed_cache_does_not_store_source_path"}}
        if self.distinct_inputs is None:
            out["distinct_inputs_unavailable_reason"] = "embed_cache_live_count_unavailable"
        if reason is not None:
            out["incomplete_reason"] = reason
        return out


def _stopped(error: str, run: _EmbedRun, **extra) -> dict:
    """索引を公開せずに打ち切るときの戻り。"""
    return {"available": True, "indexed": 0, "chunks": 0, "error": error, **extra, "embed_metrics": run.metrics(error)}


def _flush_embed(world: str, buf: list, run: _EmbedRun, guard, keys: list | None = None, advance=None, **ahead) -> bool:
    """束ねたテキストを埋め込む（取れなかった分は飛ばす）。`keys` は計算済みのキー、`ahead` は先に送った分とそのプールなど。キャッシュ DB に書けなければ False。
    `advance` があれば、終わるたびに呼んで Pass2 を先に進める。"""
    checkpoints._stop_point()
    checkpoints._space_point(world)
    _t0 = time.monotonic()
    keys = keys or [embed_cache._chunk_key(run.ec, t) for t in buf]
    _vecs, reused, embedded = embed_fill._embed_fill(
        world, buf, run.ec, guard, stop_points=True, metrics=run.measure, rebuild=True, keys=keys, **ahead)
    run.elapsed_ms += (time.monotonic() - _t0) * 1000
    run.calls_made = True
    run.add_reused(reused)
    run.embedded_total += embedded
    try:
        embed_cache._live_keys_add(world, keys)
    except OSError:
        return False
    run.complete = run.complete and reused + embedded == len(set(keys)) and not run.measure.get("destination_failed")
    if run.complete:
        run.saved += len(buf)
    if advance is not None:
        advance()
    return True


class _EarlyVectorsLost(Exception):
    """Pass1 の途中で先に送る分の、保存済みのはずのベクトルをキャッシュから読めなかった。"""


def _embed_pass(world: str, docs: list, feed: doc_feed.DocFeed, progress, run: _EmbedRun, guard, advance=None) -> str | None:
    """Pass1 を流し、打ち切るときは失敗の名前を返す（キャッシュ DB に書けない・違うモデルのキャッシュ・先に送る分のベクトルを読めない）。
    先読みする回は、照合も本文も、どの送信の直前にも停止要求を確かめる。"""
    try:
        with checkpoints.watch_stop() if embed_ahead.parallel_of(run.ec) > 1 else nullcontext():
            return None if _embed_docs(world, docs, feed, progress, run, guard, advance) else "embed_cache_write_failed"
    except embed_keep.EmbedModelMismatch:
        return "embed_model_mismatch"
    except embed_fill.EmbedCacheWriteFailed:
        base._embed_log.warning("es_index: 取れたベクトルをキャッシュへ書けませんでした（world=%s）——公開の前に中止する", world)
        return "embed_cache_write_failed"
    except _EarlyVectorsLost:
        base._embed_log.warning("es_index: 保存済みのベクトルをキャッシュから読めませんでした（world=%s）——公開の前に中止する", world)
        return "embedding_incomplete"


def _embed_docs(world: str, docs: list, feed: doc_feed.DocFeed, progress, run: _EmbedRun, guard, advance=None) -> bool:
    """Pass1: 文書を一巡して、埋め込みの対象のテキストを `_EMBED_FLUSH_CHUNKS` 件ごとに埋め込む。キャッシュ DB に書けなければ False。"""
    total_docs = len(docs)
    try:
        embed_cache._live_keys_reset(world)
        if run.refused:
            embed_cache._live_keys_add(world, list(run.refused))
    except OSError:
        base._embed_log.warning("es_index: embed キャッシュの準備に失敗（world=%s）——索引の作成前に中止する", world)
        return False
    buf: list = []
    pass1_docs_done = 0
    pass1_step = substage.begin("embed_vectors", "埋め込みを取っています", total=total_docs, logger=base._embed_log)
    with closing(embed_ahead.Ahead(world, run, guard, partial(_flush_embed, world, run=run, guard=guard, advance=advance))) as ahead:
        for d in docs:
            chunk_iter = feed.read(d)
            if chunk_iter is None:
                continue
            for _cid, _body, t, skip in chunk_iter:
                if skip:
                    continue
                run.had_eligible = True
                run.eligible_chunks += 1
                if run.refused and embed_cache._chunk_key(run.ec, t) in run.refused:
                    run.complete = False
                    run.measure["bundle_count"] = run.measure.get("bundle_count", 0) + 1
                    continue
                buf.append(t)
                if len(buf) >= embed_fill._EMBED_FLUSH_CHUNKS:
                    if not ahead.put(buf):
                        base._embed_log.warning("es_index: embed キャッシュの書込に失敗（world=%s）"
                                           "——公開の前に中止する", world)
                        return False
                    buf = []
            pass1_docs_done += 1
            pass1_step.tick(pass1_docs_done)
            if progress is not None:
                # Pass1 の進捗も呼ぶ（冷キャッシュ時は Pass1 が最長段になりうるため）。Pass2 開始時に done は一度小さく戻る
                progress(pass1_docs_done, total_docs)
        if (buf and not ahead.put(buf)) or not ahead.drain():
            base._embed_log.warning("es_index: embed キャッシュの書込に失敗（world=%s）"
                               "——公開の前に中止する", world)
            return False
    run.distinct_inputs = embed_cache._live_keys_count(world)
    return True


def _settle_embed_cache(world: str, ec, keep_embed_cache) -> bool:
    """埋め込みキャッシュの整理（文書を一巡し終えた直後に 1 回だけ）。DB に書けなければ False。
    素性を替えない回は要らない分を消す。埋め込みを使わない回と、公開中の索引の素性と違う・読めない回は、何も消さず、公開の後に残す分を控える。
    設計: docs/design/rag.md「埋め込みのキャッシュの残し方」
    """
    substage.begin("embed_cache", "埋め込みのキャッシュを整理しています", logger=base._embed_log)
    if ec is None and keep_embed_cache:  # 接続先は決まって次元だけ測れなかったときは、次に埋め込めるよう残す
        return True
    meta = None if ec is None else indices._index_meta_read(world)[0]
    switched = meta is None or not es_publish.embed_feature_matches(ec, meta)
    try:
        if not switched:
            embed_cache._prune_embed_cache(world)
            return True
        if ec is None and embed_cache._embed_cache_db_path(world).exists():
            embed_cache._live_keys_reset(world)
        embed_cache._prepare_switch(world, embed_keep.feature(ec))
    except OSError:
        if ec is None:
            base._embed_log.warning("es_index: 埋め込みのキャッシュを残す一覧に入れられませんでした（消さずに進みます・world=%s）", world)
            return True
        # DB 書込障害（ENOSPC 等）は成功扱いせず、公開の前に打ち切る（既存索引を残す）
        base._embed_log.warning("es_index: embed キャッシュの整理の書込に失敗（world=%s）——公開の前に中止する", world)
        return False
    return True


def _settle_last_switch(world: str, row: ReplaceRow) -> str | None:
    """前の回が公開の前後で止まって残した切り替えの控えに、公開中の索引を見て決着を付ける。付けられなければ失敗の名前。
    守ること: 公開中の索引を見る前に、結果の分からない付け替えに決着を付ける（この回の途中で公開中の索引が替わらないようにする）。"""
    if not es_publish.settle_sent(world, row=row):
        return "delete_failed"
    try:
        if not embed_cache._switch_pending(world):
            return None
    except OSError:
        return "embed_cache_write_failed"
    meta, failed = indices._index_meta_read(world)
    if failed:
        return "es_unreachable"
    try:
        embed_cache._settle_switch(world, embed_keep.published_feature(meta))
    except OSError:
        return "embed_cache_write_failed"
    return None


def _index_meta_for(world: str, ec, embed_feature_applies: bool, refs: str | None = None) -> dict:
    """新しい索引の `_meta` に刻む値（`content_sig` は入れない）。`refs` は Infinity のモデルの中身を照合する控え。"""
    human_md_sig = freshness._human_md_config_sig(world)
    if human_md_sig == freshness._HUMAN_MD_PENDING_SENTINEL:
        # pending センチネルは meta に書かず `None` にする（確定した版だけを書く。bulk 成功後に呼び出し元がマーカーを確定する）
        human_md_sig = None
    emeta = {"world_id": world,  # 帰属を索引自身に刻む（孤児リコンサイルの所有者判定）
             "mapping_version": freshness.ES_MAPPING_VERSION,  # マッピング／チャンクメタの版（変わったら reindex）
             "arms_sig": freshness._arms_config_sig(),  # アーム構成（変わったら reindex・fail-safe で None もありうる）
             "human_md_sig": human_md_sig,  # human_md 版（pending は書かない）
             "analyzer_config_sig": freshness._analyzer_config_sig()}  # コード解析アナライザの有効構成（変わったら reindex）
    emeta["source_excluded"] = True  # ソース（登録コードと汎用コード）のチャンクを含まない索引（印の無い旧索引は `needs_reindex` が張り直す）
    if doc_chunks._CHUNK_LINES != doc_chunks._CHUNK_LINES_DEFAULT:  # 既定(40)時は書かない
        emeta["chunk_lines"] = doc_chunks._CHUNK_LINES  # legacy チャンク粒度（既定と異なるときだけ記録・drift 検知用）
    # `content_sig` は bulk が全バッチ成功した後に書く（`_confirm_content_sig`）。先に書くと、途中でプロセスが落ちたとき「一部だけ入った索引＋有効な content_sig」が残りうる。後書きなら、どう落ちても content_sig が無い＝付け替えもされない（fail-closed）
    if embed_feature_applies:
        emeta.update({"embed_provider": ec["provider"], "embed_model": ec["model"], "dim": ec["dim"],
                      "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID,  # 前処理アルゴリズム版（`_chunk_key` と同じ材料）
                      "quant": embeddings.ES_VECTOR_QUANT})  # ES へ渡すベクトルの縮め方
        if ec["provider"] == "infinity":
            emeta["embed_url"] = ec["url"]
            if refs:
                emeta["embed_refs"] = refs
    return emeta


class _BulkProgress:
    """Pass2 の進み具合。埋め込みと重ねている間は出さない（Pass1 の目盛りと行き来させない）。"""

    def __init__(self, world: str, total: int, progress, run: _EmbedRun):
        self.world, self.total, self.progress, self.run, self.step = world, total, progress, run, None

    def show(self, done: int, *, report: bool = True) -> None:
        """見終えた文書数を出す。最初に出すときは段を始め、0/total を明示通知する（間引きラッパーが Pass1 完走時の done を覚えているため）。"""
        if not self.run.embed_done:
            return
        if self.step is None:
            self.step = substage.begin("es_bulk", "全文索引に書き込んでいます", total=self.total, logger=base._embed_log,
                                       note=checkpoints._free_space_note(self.world))
            if self.progress is not None:
                self.progress(0, self.total)
            if not done:
                return
        self.step.tick(done)
        if report and self.progress is not None:
            self.progress(done, self.total)


def _bulk_steps(world: str, docs: list, feed: doc_feed.DocFeed, progress, sender, run: _EmbedRun):
    """Pass2 のジェネレータ: チャンクを 1 件ずつ受け取り、`_EMBED_FLUSH_CHUNKS` 件ごとにグループ化して bulk 送信する。
    次に送るグループの埋め込みがまだキャッシュに入りきっていなければ yield して待つ。守ること: Pass1 が終わる（`run.embed_done`）まで return しない。
    戻りは `(索引した文書数, チャンク数, rag を使えなかった文書の内訳, ES の部分更新の控え {rel: DocMark})`。"""
    flush = partial(bulk._flush_doc_group, sender, world)
    embed = (run.ec, run.ec is not None)
    eligible = 0   # 受け取った、埋め込みの対象の断片の数（Pass1 と同じ順に数える）
    n_docs = 0
    total_chunks = 0
    rag_degraded_docs: list = []
    marks: dict = {}
    g_ids: list = []
    g_bodies: list = []
    g_texts: list = []
    g_no_embed: list = []
    # `docs_done` は Pass2 が見終えた文書数（対象外の文書も含む）。`n_docs`（実際に索引した文書数）とは別に持ち、対象外が連続しても `total_docs` へ収束させる
    docs_done = 0
    shown = _BulkProgress(world, len(docs), progress, run)
    shown.show(0)
    for d in docs:
        while feed.waiting():
            yield
        mark, chunk_iter, degraded_entry = feed.take(d)
        if degraded_entry is not None:
            rag_degraded_docs.append(degraded_entry)
        if (e := doc_marks.entry(mark, chunk_iter, degraded_entry)) is not None:
            marks[d["name"]] = e
        if chunk_iter is None:
            docs_done += 1
            shown.show(docs_done)
            continue
        n_docs += 1
        docs_done += 1
        shown.show(docs_done, report=False)
        for cid, body, text, skip in chunk_iter:
            g_ids.append(cid)
            g_bodies.append(body)
            g_texts.append(text)
            g_no_embed.append(skip)
            total_chunks += 1
            eligible += not skip
            if len(g_ids) >= embed_fill._EMBED_FLUSH_CHUNKS:
                while not run.may_send(eligible):
                    yield
                if not flush(g_ids, g_bodies, g_texts, g_no_embed, *embed):
                    break
                g_ids, g_bodies, g_texts, g_no_embed = [], [], [], []
                shown.show(docs_done)
        if sender.failed:
            break
    if not sender.failed and g_ids:
        while not run.may_send(eligible):
            yield
        flush(g_ids, g_bodies, g_texts, g_no_embed, *embed)
    while not run.embed_done:
        yield
    shown.show(docs_done)   # 末尾の leftover が 0 件でも最終呼び出し（`done == total`）を必ず 1 回行う
    return n_docs, total_chunks, rag_degraded_docs, marks


class _Writer:
    """作成中の物理索引 1 つと、そこへ送る Pass2。
    守ること: 索引を作るのは、宛先のモデルを確かめて控え（`embed_refs`）が決まってから。公開はしない。"""

    def __init__(self, world: str, run: _EmbedRun, row: ReplaceRow, scan: tuple, progress):
        self.world, self.run, self.row, self.scan, self.progress = world, run, row, scan, progress
        self.sender = self.new_idx = self.refs = self.steps = None
        self._tried = False

    def open(self, refs: str | None) -> dict | None:
        """新しい物理索引を作り、Pass2 を始められるようにする。作れなければ打ち切りの戻り。"""
        world, run, ec = self.world, self.run, self.run.ec
        if not _drop_stale_physicals(world, row=self.row):  # 前回落ちた作りかけを片付けられないまま新しく作らない
            return _stopped("delete_failed", run)
        # `ec` が有効なら、埋め込み対象チャンクが無い・取れなかったチャンクがある資料フォルダも「この構成」の索引なので emeta に埋め込み素性を書く
        # （書かないと `needs_reindex()` が毎 sync 不一致になる）。取れなかったチャンクは `fill_missing_vectors` が後から足す
        emeta = _index_meta_for(world, ec, ec is not None, refs)
        checkpoints._space_point(world)  # 古い索引を消す前に空きを確かめる（対象が 0 件でも止める）
        if (short := _rebuild_space_shortfall(world)):  # 空きが足りなければ古い索引に触れず止める
            return _stopped("insufficient_space", run, **short)
        if not indices.ensure_index(world, dim=ec["dim"] if ec is not None else None, emeta=(emeta or None)):
            return _stopped(indices._create_error.pop(world, "create_failed"), run)
        self.new_idx = indices._building.get(world)  # ensure_index が作った物理索引（差し替えられた場合は None＝エイリアス名のまま）
        self.refs = refs
        self.sender = bulk._StreamingBulkSender(world, self.new_idx)
        self.steps = _bulk_steps(world, *self.scan, self.progress, self.sender, run)
        return None

    def advance(self) -> None:
        """Pass1 の途中で、キャッシュに入った分まで Pass2 を進める。索引を作れなかったら、Pass1 の後の `open` に任せる。"""
        run = self.run
        if self.sender is None:
            if self._tried or not run.complete or run.saved < _OVERLAP_MIN_CHUNKS:
                return
            self._tried = True
            refs = embed_keep.index_refs(self.world, run.ec, has_vectors=True)
            if refs is None or self.open(refs) is not None:
                return
        next(self.steps)
        if self.sender.missing:   # ここまでに送った分は全部キャッシュに入っている。欠けたなら、キャッシュを読めなかった
            raise _EarlyVectorsLost()


def _bulk_pass(writer: _Writer) -> tuple:
    """Pass1 とその確かめが終わった後に、Pass2 を最後まで流す。戻りは `_bulk_steps` の戻り。"""
    writer.run.embed_done = True
    while True:
        try:
            next(writer.steps)
        except StopIteration as done:
            return done.value


def _rag_report(rag_degraded_docs: list, sender, run: _EmbedRun) -> dict:
    """戻りに添える、rag を使えなかった文書とベクトルの無いチャンクの報告。"""
    rag_report = {"rag_degraded": len(rag_degraded_docs)}
    if rag_degraded_docs:
        rag_report["rag_degraded_docs"] = rag_degraded_docs
        by_reason: dict = {}
        for entry in rag_degraded_docs:
            by_reason[entry["reason"]] = by_reason.get(entry["reason"], 0) + 1
        rag_report["rag_degraded_by_reason"] = by_reason
    if sender.missing:
        rag_report["vectors_missing"] = sender.missing  # ベクトル無しで入れたチャンク（次の同期で足す）
    if run.ec is not None and run.had_eligible and sender.missing >= run.eligible_chunks and not embedding_choice.deferred():
        rag_report["embed_degraded"] = True    # ベクトルを持つチャンクが 1 件も無い（全文検索のみ）
    return rag_report


def _confirm_and_swap(world: str, content_sig, row: ReplaceRow, sender, new_idx, dim, counts: tuple, run: _EmbedRun,
                      embed_feature_applies: bool) -> tuple[dict | None, Held | None]:
    """全バッチの成否を確かめて鮮度署名を確定し、付け替えを待つ索引を返す。失敗なら作りかけの物理索引を捨てて `(結果, None)`。"""
    n_docs, total_chunks, rag_degraded_docs, marks = counts
    substage.begin("es_swap", "全文索引を確定し、付け替えています", logger=base._embed_log)
    if embedding_choice.deferred() and embed_feature_applies:
        run.reused_total = sender.deferred_reused
        run.eligible_chunks = sender.with_vectors + sender.missing
        run.had_eligible = bool(run.eligible_chunks)
        run.measure["bundle_count"] = run.eligible_chunks
    rag_report = _rag_report(rag_degraded_docs, sender, run)

    def _failure(error: str) -> dict:
        sender.close()
        _discard_building(world)  # 作りかけの物理索引だけ捨てる（エイリアスの指す古い索引はそのまま）
        out = {"available": True, "indexed": 0, "chunks": 0, "error": error, **rag_report,
               "embed_metrics": run.metrics(error)}
        if run.calls_made:
            out["embed_elapsed_ms"] = round(run.elapsed_ms)
        return out

    if not sender.finish():   # 飛んでいる送信を全部待ってから失敗の名前を読む（失敗していれば残りは送らない）
        return _failure(sender.error), None
    if n_docs > 0 and total_chunks == 0:
        # 文書があるのにチャンク 0 件は索引の異常として扱い、付け替えない（次回 sync が再索引する）。空の資料フォルダ（`n_docs==0`）は対象外
        return _failure("no_chunks"), None
    if dim and total_chunks >= bulk._ES_COMPACT_MIN_CHUNKS:  # 詰めるのはベクトルを持つ索引だけ
        substage.begin("es_compact", "検索の索引を詰めています", logger=base._embed_log, note=checkpoints._free_space_note(world))
        bulk._compact_building(world, sender.idx)
        substage.begin("es_swap", "全文索引を確定し、付け替えています", logger=base._embed_log)
    indices._restore_refresh_interval(world, new_idx)  # 全バッチ成功＝最終 refresh で可視化済み・背景 refresh を通常へ戻す
    if failure := freshness._confirm_content_sig(world, content_sig, new_idx, row=row):
        return _failure(failure), None
    out = {"available": True, "indexed": n_docs, "chunks": total_chunks,
           "vectors": bool(embed_feature_applies and run.had_eligible and sender.missing < run.eligible_chunks),
           "embedded": run.embedded_total, "reused": run.reused_total, **rag_report,
           "embed_metrics": run.metrics()}
    if run.calls_made:
        # `embed_elapsed_ms`: 埋め込み呼び出しの合計所要時間。一度も呼んでいなければキーを付けない（0 と欠落を区別する）
        out["embed_elapsed_ms"] = round(run.elapsed_ms)
    missing = sender.missing
    return None, Held(world, new_idx, lambda: _swap(world, row, new_idx, marks, out, rag_report, run, missing))


def _swap(world: str, row: ReplaceRow, new_idx, marks: dict, out: dict, rag_report: dict, run: _EmbedRun, missing: int) -> dict:
    """エイリアスを `new_idx` へ付け替え、部分更新の控えを書いて結果を返す。付け替えられなければ作りかけの物理索引を捨てる（確かめられないときは残す）。"""
    substage.begin("es_swap", "全文索引を確定し、付け替えています", logger=base._embed_log)
    try:
        if new_idx is not None:
            indices._building[world] = new_idx
        try:
            swap = _activate_index(world, new_idx, row=row) if new_idx is not None else es_publish.ACTIVATED
        except BaseException:   # 行を確かめられない・止まった: 付け替えていない作りかけの物理索引を残さない
            _discard_building(world)
            raise
        if swap != es_publish.ACTIVATED:
            error = "alias_swap_failed" if swap == es_publish.NOT_ACTIVATED else "alias_swap_unknown"
            _discard_building(world)
            failed = {"available": True, "indexed": 0, "chunks": 0, "error": error, **rag_report,
                      "embed_metrics": run.metrics(error)}
            if run.calls_made:
                failed["embed_elapsed_ms"] = round(run.elapsed_ms)
            return failed
        try:
            embed_cache._settle_switch(world, embed_keep.feature(run.ec))
        except OSError:   # 次の更新か手放しの前に決着を付ける
            base._embed_log.warning("es_index: 埋め込みのキャッシュの残す一覧を直せませんでした（次の更新で直します・world=%s）", world)
        if new_idx is not None:
            _write_marks(world, new_idx, marks, row)
        base._embed_log.info("es_index: 全文検索の登録が終わりました: world=%s・文書 %d 件・チャンク %d 件・埋め込みを取った %d 件"
                             "・キャッシュから %d 件・ベクトル無し %d 件",
                             world, out["indexed"], out["chunks"], run.embedded_total, run.reused_total, missing)
        return out
    finally:
        indices._building.pop(world, None)
        substage.end()


def _write_marks(world: str, idx: str, marks: dict, row: ReplaceRow) -> None:
    """公開した索引 `idx` の ES の部分更新の控えを丸ごと書く（書けなくても成功のまま・次の更新は全体の作り直しへ戻る）。"""
    try:
        es_marks.write_all(world, idx, marks, row=row)
    except Exception:
        base._log.warning("es_index: 部分更新の控えを書けませんでした（次の更新は全体を作り直します）: world=%s", world, exc_info=True)


def _index_world(world: str, settings, content_sig, progress, row: ReplaceRow,
                 early: _EmbedRun | None = None) -> tuple[dict | None, Held | None]:
    """① 埋め込みの宛先を決める ② Pass1 で埋め込みを取る（接続先の障害で欠けたら止める） ③ キャッシュを整理する ④ 新しい物理索引を作る ⑤ Pass2 で送る ⑥ 確定して付け替えを待つ。
    Infinity で並列 2 以上なら、④と⑤の途中までを②と重ねる（`_Writer.advance`・作った索引は、打ち切れば `build_index` が捨てる）。
    `(結果, None)` か `(None, 付け替えを待つ索引)`。"""
    checkpoints._stop_point()
    if not base.available():
        return {"available": False, "indexed": 0, "chunks": 0,
                "embed_metrics": {"available": False,
                                  "unavailable_reason": "elasticsearch_unavailable"}}, None
    # `cfg()` と `cloud_selected_but_unavailable()` を同じ system_settings スナップショットで呼ぶ（kill-switch 有効時は読まない）
    sys_s = base._embed_system_settings_snapshot()
    ec, abort, keep_embed_cache = es_publish.resolve_embed_target(world, base._settings(settings), sys_s)
    if keep_embed_cache and embedding_choice.deferred():
        return {"available": True, "indexed": 0, "chunks": 0, "error": "embedding_dim_unknown"}, None
    if abort:  # 何も作る前に打ち切る（既存索引を BM25 のみで置き換えない）
        return {"available": True, "indexed": 0, "chunks": 0, "error": "embedding_cloud_unavailable",
                "embed_metrics": {"available": False,
                                  "unavailable_reason": "embedding_cloud_unavailable"}}, None

    derived = worlds.derived_rag_dir(world)  # RAG 正本層
    rag_exts = rag_chunks._rag_chunk_source_exts()
    docs = corpus_docs.world_documents(world, include_rag=True)
    # 重要度は資料フォルダ全体を 1 回だけ解決し（`res_map`）、各文書のチャンク組み立てへ使い回す
    wd = worlds.world_dir(world)
    res_map = importance.resolve_for_world(world, root=wd) if wd else {}

    run = _EmbedRun(ec)
    if early is not None and ec is not None:
        run.carry(early)
    if (err := _settle_last_switch(world, row)):
        return _stopped(err, run), None
    guard = embed_fill._EmbedGuard(world)
    if early is not None:
        guard.consecutive = early.consecutive
    lapped = ec is not None and not embedding_choice.deferred() and embed_ahead.parallel_of(ec) > 1
    feed = doc_feed.DocFeed(world, derived, rag_exts, res_map, share=lapped)
    writer = _Writer(world, run, row, (docs, feed), progress)
    if ec is not None and not embedding_choice.deferred() and (err := _embed_pass(
            world, docs, feed, progress, run, guard, writer.advance if lapped else None)):
        return _stopped(err, run), None
    if (failed := run.measure.get("destination_failed", 0)) and (ec["provider"] == "infinity" or es_publish.index_has_vectors(world)):
        # 守ること: 接続先の障害で欠けた索引を、ベクトルのある索引と入れ替えない（キャッシュも整理しない）。
        # Infinity は公開中の索引が無くても止める（モデルを確かめられないキャッシュだけの索引を作らない）
        base._embed_log.warning("es_index: 埋め込みの接続先の障害で %d 件を取れませんでした。公開中の索引を残して止めます（world=%s）",
                                failed, world)
        return _stopped("embedding_incomplete", run, embed_failed=failed), None
    refs = None
    if ec is not None and ec["provider"] == "infinity":  # キャッシュの整理は控えごと消しうるので、その前に読む
        has_vectors = bool(run.embedded_total or run.reused_total)
        refs = embed_keep.index_refs(world, ec, has_vectors=has_vectors)
        if (refs is None and has_vectors) or (writer.sender is not None and refs != writer.refs):
            return _stopped("embedding_incomplete", run), None
        if refs is None and embedding_choice.deferred():  # 控えの無い索引へ入れ替えると、後から補充も意味検索もできない
            return _stopped("embed_model_unconfirmed", run), None
    if not embedding_choice.deferred() and not _settle_embed_cache(world, ec, keep_embed_cache):
        return _stopped("embed_cache_write_failed", run), None

    if writer.sender is None and (stopped := writer.open(refs)) is not None:
        return stopped, None
    counts = _bulk_pass(writer)
    return _confirm_and_swap(world, content_sig, row, writer.sender, writer.new_idx, ec["dim"] if ec is not None else None,
                             counts, run, ec is not None)
