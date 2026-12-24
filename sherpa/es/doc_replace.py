"""文書ごとの断片の入れ替え（`replace_documents`）。"""
from __future__ import annotations

import itertools
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

from .. import corpus_docs, embedding_choice, embeddings, es_publish, worlds
from ..ingest import importance
from ..store import es_marks
from ..store.replace_rows import ReplaceRow
from . import base, indices, embed_ahead, embed_cache, embed_fill, embed_keep, rag_chunks, doc_chunks, bulk, checkpoints, doc_marks, freshness

_log = logging.getLogger("sherpa")
_SCROLL_PAGE = 1000
_KEY_CHECK_BATCH = 100   # キャッシュのキーを消してよいかの確かめで、本文を一度に読み直す断片の数
_KEY_CHECK_MAX = 2000    # 確かめるキーがこの数を超えたら、確かめを飛ばしてキーを残す（確かめはキー 1 つにつき問い合わせ 1 回）


@dataclass
class _DocPlan:
    """1 文書の、原本のパスと、複製の中へ入れた新しい断片の ID と、ベクトルつきの断片の数・入れ替える前の断片の数（本文は持たない）。
    `entry` は ES の部分更新の控えの 1 行（ES に入れない・無くなった文書は None）。`d` は列挙済みの文書（あれば分類し直さない）、
    `removed` は資料フォルダから無くなった文書（古い断片を消すだけ）。
    """
    rel: str
    path: Path
    new_ids: set = field(default_factory=set)
    vectors: int = 0
    old_n: int = 0
    entry: es_marks.DocMark | None = None
    d: dict | None = None
    removed: bool = False


@dataclass
class _Plan:
    """複製の中へ入れた新しい断片の記録（ID とキャッシュのキーの文字列・件数だけ。本文とベクトルは持たない）。`keys` は全部の文書の新しい断片のキー。
    `res_map` は資料フォルダの重要度の解決結果（送るときに文書ごとの読み手を作るのに使う）。
    `whole` は資料フォルダの更新の部分更新（`es.partial`）として入れる: 全体の作り直しと同じく、読めない文書は外して理由を控えの行（`entry.degraded`）に残し、
    埋め込みを取れなかった断片はベクトル無し（`vector_status: missing`）で入れる。`progress(done, total)` は文書ごとに呼ぶ。
    """
    docs: list = field(default_factory=list)
    res_map: dict = field(default_factory=dict)
    keys: set = field(default_factory=set)
    chunks: int = 0
    vectors: int = 0
    embedded: int = 0
    reused: int = 0
    deleted: int = 0
    total: int | None = None
    drop_keys: list = field(default_factory=list)
    whole: bool = False
    missing: int = 0
    progress: object = None
    guard: object = None
    measure: dict = field(default_factory=dict)
    embed_ms: float = 0.0
    embed_calls: int = 0


def _fail(error: str) -> dict:
    return {"available": True, "error": error}


def _precheck(world: str, content_sig: str) -> tuple:
    """① 公開中の索引に何も書かずに確かめる（索引がある・今の署名の世代・埋め込みの素性が今の設定と同じ）。返値 `(meta, ec, error の戻り値)`。"""
    meta, failed = indices._index_meta_read(world)
    if meta is None:
        return None, None, _fail("es_unreachable" if failed else "index_missing")
    if meta.get("content_sig") != content_sig:
        return None, None, _fail("index_stale")
    if indices.count(world) is None:
        return None, None, _fail("count_failed")
    ec = embeddings.cfg(base._settings(None), system_settings=base._embed_system_settings_snapshot())
    ec, err = es_publish.update_embed_target(ec, meta)
    return meta, ec, (_fail(err) if err else None)


def ready(world: str, content_sig: str) -> str | None:
    """公開中の索引に何も書かずに、入れ替えを始められるか（ES に届く・索引がある・今の署名の世代・埋め込みの素性が今の設定と同じ・別名の先が 1 つ）。だめなら理由。
    複製に要る空きは見ない（前の回の残りの片付けの後に `_prepare` が確かめる）。
    """
    if not base.available():
        return "unavailable"
    _meta, _ec, err = _precheck(world, content_sig)
    return err["error"] if err else _target_problem(indices._alias_targets(world))


def _target_problem(targets) -> str | None:
    """別名の先 `targets` が 1 つか。だめなら理由。読むだけ。"""
    if targets is None:
        return "es_unreachable"
    if not isinstance(targets, list) or len(targets) != 1:
        return "index_stale"
    return None


def _chunk_reader(world: str, doc: _DocPlan, plan: _Plan) -> tuple:
    """新しい断片を 1 件ずつ取り出す読み手と、読めないときの error。ソースは元から ES に無い（読み手は空）。控えの 1 行を `doc.entry` に置く。
    `plan.whole` なら読めない文書は error にせず外す（全体の作り直しと同じ扱い・理由は `doc.entry.degraded`）。
    """
    derived, rag_exts = worlds.derived_rag_dir(world), rag_chunks._rag_chunk_source_exts()
    if doc.removed:
        found: list = []
    elif doc.d is not None:
        found = [doc.d]
    else:
        found = corpus_docs.iter_world_documents(world, include_rag=True, root=worlds.world_dir(world),
                                                 files=[(Path(doc.path), doc.rel)], subset=True)
    readers: list = []
    for d in found:
        mark = doc_marks.doc_mark(world, d, derived, rag_exts, plan.res_map)
        chunk_iter, degraded = doc_chunks._iter_doc_chunk_records(world, d, derived, rag_exts, plan.res_map)
        doc.entry = doc_marks.entry(mark, chunk_iter, degraded)
        if chunk_iter is None:
            if not plan.whole and not doc_chunks._is_source_doc(d) and (degraded or {}).get("reason") != "empty_text":
                return None, "chunk_read_failed"
            continue
        readers.append(chunk_iter)
    return itertools.chain.from_iterable(readers), None


def _prepare(world: str, docs: list, row: ReplaceRow, content_sig: str, res_map: dict | None = None) -> tuple:
    """① 始める前。返値 `(ec, 計画（文書ごとのパスと識別子だけ）, 公開中の索引 A, error の戻り値)`。
    前の回の残りの片付け（切り替えの決着・公開していない索引の削除・A の書き込み禁止の解除）を、ほかの確かめより先にする。
    空き（ES と埋め込みキャッシュの置き場）は片付けの後に確かめ、取り込みの run の中で足りなければ `background.LowDiskStop`。
    重要度の解決結果 `res_map` が渡されなければ、資料フォルダの木を歩いて解決する。
    """
    if not base.available():
        return None, None, None, {"available": False, "error": "unavailable"}
    cleaned = es_publish.drop_stale_physicals(world, row=row)
    targets = indices._alias_targets(world)
    if isinstance(targets, list) and len(targets) == 1:
        es_publish.set_write_block(targets[0], False)   # 残りの索引を消せなかった回でも外す
    if not cleaned:
        return None, None, None, _fail("delete_failed")
    _meta, ec, err = _precheck(world, content_sig)
    if err:
        return None, None, None, err
    if res_map is None:
        wd = worlds.world_dir(world)
        res_map = importance.resolve_for_world(world, root=wd, sig=content_sig) if wd else {}   # 資料フォルダの木を歩くのは 1 回だけ
    plan = _Plan(docs=[_DocPlan(rel, Path(rp)) for rel, rp in docs], res_map=res_map)
    problem = _target_problem(targets)
    if problem:
        return None, None, None, _fail(problem)
    err_name = checkpoints._replace_space_point(world, indices._store_bytes(targets), embedding=ec is not None)
    if err_name:
        return None, None, None, _fail(err_name)
    return ec, plan, targets[0], None


def _clone(world: str, src: str) -> str | None:
    """② 公開中の索引 `src` を書き込み禁止にして複製する。作った複製の名前（失敗は None＝複製は捨てた）。`src` の書き込み禁止は必ず外す。
    複製のマージの段は ES の既定へ戻す（作り直しのための細かい段のままだと、入れ替えの小さなセグメントが大きなセグメントを書き直させる）。
    """
    dst = indices._new_physical_name(world)
    indices._building[world] = dst
    ok = False
    try:
        ok = es_publish.set_write_block(src, True) and es_publish.clone_index(src, dst)
        if ok:
            indices.reset_merge_policy(dst)
    finally:
        if not es_publish.set_write_block(src, False):
            _log.warning("es_index: 公開中の索引の書き込み禁止を外せませんでした（次の更新・足し直しで外します）: %s", src)
        if not ok:
            es_publish.discard_building(world)
    return dst if ok else None


def _count(idx: str, query: dict) -> int | None:
    return indices.query_count(idx, query)


def _doc_query(rel: str, *, vectors: bool = False) -> dict:
    term = {"term": {"doc_id": rel}}
    return {"bool": {"filter": [term, {"exists": {"field": "embedding"}}]}} if vectors else term


def _embed(world: str, texts: list, ec, plan: _Plan) -> tuple:
    """断片の埋め込み `(vectors, reused, embedded)`。`plan.whole` なら区切りで止める要求を確かめ、続けて失敗したら問い合わせを打ち切り、所要時間を数える。"""
    if not plan.whole:
        return embed_fill._embed_fill(world, texts, ec)
    t0 = time.monotonic()
    out = embed_fill._embed_fill(world, texts, ec, plan.guard, stop_points=True, metrics=plan.measure)
    plan.embed_ms += (time.monotonic() - t0) * 1000
    plan.embed_calls += 1
    return out


def _embed_parts(world: str, parts: list, ec, plan: _Plan) -> tuple:
    """`parts`（`[(文書, 断片の列)]`）の埋め込みの対象をまとめて `_embed` へ渡す。返値は `_embed` と同じ。
    複数の文書をまとめた送信が失敗したら、文書ごとに取り直す（1 文書の失敗でほかの文書のベクトルを欠かさない）。"""
    by_doc = [ts for ts in ([c[2] for c in chunks if not c[3]] for _doc, chunks in parts) if ts]
    texts = [t for ts in by_doc for t in ts]
    if len(by_doc) == 1:
        return _embed(world, texts, ec, plan)
    failed, consecutive = plan.guard.failed_groups, plan.guard.consecutive
    out = _embed(world, texts, ec, plan)
    if plan.guard.failed_groups == failed:   # 取れたか、宛先を確かめられず送っていない
        return out
    plan.guard.consecutive = consecutive     # 見限りの回数は、文書ごとの失敗で数える
    plan.measure["bundle_count"] -= len(texts)
    got = [_embed(world, ts, ec, plan) for ts in by_doc]
    return [v for vecs, _r, _e in got for v in vecs], sum(g[1] for g in got), sum(g[2] for g in got)


def _send_group(world: str, sender, ec, parts: list, plan: _Plan) -> str | None:
    """断片のひとまとまり `parts`（`[(文書, 断片の列)]`）に埋め込みを付けて送る。失敗なら理由（取れなければ `embedding_failed`。`plan.whole` ならベクトル無しで入れる。
    キャッシュの分が今の宛先と違うモデルなら `embed_model_mismatch`）。"""
    group = [c for _doc, chunks in parts for c in chunks]
    owners = [doc for doc, chunks in parts for _c in chunks]
    ids = [g[0] for g in group]
    bodies = [g[1] for g in group]
    texts = [g[2] for g in group]
    embed_idx = [i for i, g in enumerate(group) if not g[3]]
    vec_by_idx: dict = {}
    if ec is not None and embed_idx:
        try:
            vecs, reused, embedded = _embed_parts(world, parts, ec, plan)
        except embed_keep.EmbedModelMismatch:
            return "embed_model_mismatch"
        if any(v is None for v in vecs) and not plan.whole:
            return "embedding_failed"
        for i, v in zip(embed_idx, vecs):
            if v is None:
                bodies[i] = {**bodies[i], "vector_status": "missing"}
                plan.missing += 1
            else:
                vec_by_idx[i] = v
        plan.reused += reused
        plan.embedded += embedded
        plan.keys.update(embed_cache._chunk_key(ec, texts[i]) for i in embed_idx)
        for i, v in vec_by_idx.items():
            if embeddings.vector_to_es_bytes(v) is not None:
                plan.vectors += 1
                owners[i].vectors += 1
    for doc, cid in zip(owners, ids):
        doc.new_ids.add(cid)
    plan.chunks += len(ids)
    return None if sender.send_group(ids, bodies, vec_by_idx) else (sender.error or "bulk_failed")


def _send_new(world: str, idx: str, ec, plan: _Plan) -> str | None:
    """新しい断片を複製 `idx` へ送る。読めない文書があれば理由を返す。送り手は成功・失敗どちらでも閉じる。
    部分更新（`plan.whole`）で Infinity の並列が 2 以上なら、小さい文書の断片をまたいでまとめる。ほかは文書ごとに送る。
    送る単位の前ごとに空きを確かめる（`checkpoints._space_point`）。
    守ること: 読み手は 1 文書ずつ作る（本文を同時に持つのは 1 文書分と、上限のあるまとまりまで）。
    """
    sender = bulk._StreamingBulkSender(world, idx)
    try:
        bundled = plan.whole and ec is not None and embed_ahead.parallel_of(ec) > 1
        err = (_send_bundled if bundled else _send_each)(world, sender, ec, plan)
        if err:
            return err
        return None if sender.finish() else _sender_error(sender, "bulk_failed")
    finally:
        sender.close()


def _send_each(world: str, sender, ec, plan: _Plan) -> str | None:
    """文書ごとに、断片を `_EMBED_FLUSH_CHUNKS` 件ずつ送る。失敗なら理由。"""
    for n, doc in enumerate(plan.docs, start=1):
        reader, rerr = _chunk_reader(world, doc, plan)
        if rerr:
            return rerr
        while True:
            group = list(itertools.islice(reader, embed_fill._EMBED_FLUSH_CHUNKS))
            if not group:
                break
            if plan.whole:
                checkpoints._stop_point()
            checkpoints._space_point(world)
            err = _send_group(world, sender, ec, [(doc, group)], plan)
            if err:
                return _sender_error(sender, err)
        if plan.progress is not None:
            plan.progress(n, len(plan.docs))
    return None


def _send_bundled(world: str, sender, ec, plan: _Plan) -> str | None:
    """`_bundles` のまとまりごとに送る。失敗なら理由。進捗は、断片を送り終えた文書の分だけ 1 件ずつ進める。
    守ること: どの埋め込みの送信の直前にも停止要求を確かめる（`checkpoints.watch_stop`）。"""
    done = 0
    with checkpoints.watch_stop():
        for parts, finished in _bundles(world, plan):
            if parts:
                checkpoints._stop_point()
                checkpoints._space_point(world)
                err = _send_group(world, sender, ec, parts, plan)
                if err:
                    return _sender_error(sender, err)
            if plan.progress is not None:
                for n in range(done + 1, finished + 1):
                    plan.progress(n, len(plan.docs))
            done = finished
    return None


def _bundles(world: str, plan: _Plan):
    """部分更新の断片を、文書の順のまま `_EMBED_FLUSH_CHUNKS` 件・本文 `_ES_BULK_BATCH_MAX_BYTES` バイトまでにまとめ、
    `([(文書, 断片の列)], ここまでで読み終えた文書の数)` を順に返す。1 件で上限を超える断片は、それだけで 1 つのまとまりにする。
    守ること: 1 文書を読み切ってから次の読み手を作る。"""
    parts: list = []
    count = size = 0
    for n, doc in enumerate(plan.docs):
        checkpoints._stop_point()
        reader, _err = _chunk_reader(world, doc, plan)   # 部分更新では、読めない文書も error にならない
        for chunk in reader:
            n_bytes = len(chunk[2].encode()) + len((chunk[1].get("text") or "").encode())
            if parts and (count >= embed_fill._EMBED_FLUSH_CHUNKS or size + n_bytes > bulk._ES_BULK_BATCH_MAX_BYTES):
                yield parts, n
                parts, count, size = [], 0, 0
            if not parts or parts[-1][0] is not doc:
                parts.append((doc, []))
            parts[-1][1].append(chunk)
            count += 1
            size += n_bytes
    yield parts, len(plan.docs)


def _sender_error(sender, err: str) -> str:
    """送り手が失敗していれば、飛んでいる送信を全部待ってから決めた送り手の失敗の名前。そうでなければ `err`。"""
    if sender.failed:
        sender.drain()
        return sender.error or err
    return err


def _scroll_each(idx: str, query: dict, source, on_page) -> bool:
    """`query` に当たる断片を scroll で 1 ページずつ `on_page(hits)` へ渡す（全部をためない）。`on_page` が真を返したらそこでやめて True を返す。"""
    res = base._req("POST", f"/{idx}/_search?scroll=1m",
                    {"size": _SCROLL_PAGE, "query": query, "_source": source, "sort": ["_doc"]})
    scroll_id = res.get("_scroll_id")
    try:
        while True:
            page = indices.scroll_page(res)
            if not page:
                return False
            if on_page(page):
                return True
            res = base._req("POST", "/_search/scroll", {"scroll": "1m", "scroll_id": scroll_id})
            scroll_id = res.get("_scroll_id") or scroll_id
    finally:
        if scroll_id:
            try:
                base._req("DELETE", "/_search/scroll", {"scroll_id": scroll_id})
            except Exception:
                pass


def _text_used_elsewhere(idx: str, rels: list, text: str) -> bool:
    """`rels` 以外の文書の埋め込み付きの断片に、本文がまったく同じものがあるか。確かめられなければ True（キーを残す側）。"""
    others = {"term": {"doc_id": rels[0]}} if len(rels) == 1 else {"terms": {"doc_id": rels}}
    try:
        res = base._req("POST", f"/{idx}/_search", {
            "size": 100, "_source": ["text"],
            "query": {"bool": {"filter": [{"exists": {"field": "embedding"}}],
                               "must_not": [others],
                               "must": [{"match_phrase": {"text": text}}]}}})
        page = indices.scroll_page(res)
        return len(page) >= 100 or any(h["_source"]["text"] == text for h in page)
    except Exception:
        return True


def _stale_ids(idx: str, doc: _DocPlan) -> list:
    """③ 複製の中のその文書の古い断片のうち、新しい側に無い ID の一覧。"""
    stale: list = []
    _scroll_each(idx, _doc_query(doc.rel), False,
                 lambda page: stale.extend(h["_id"] for h in page if h["_id"] not in doc.new_ids))
    return stale


def _texts_by_id(idx: str, ids: list) -> dict:
    """`ids` の断片の本文 `{ID: 本文}`。読めなければ空（キーを残す側）。"""
    try:
        res = base._req("POST", f"/{idx}/_search", {"size": len(ids), "_source": ["text"], "query": {"ids": {"values": ids}}})
    except Exception:
        return {}
    return {h["_id"]: (h.get("_source") or {}).get("text") for h in (res.get("hits") or {}).get("hits") or []}


def _unused_keys(src: str, ec, plan: _Plan) -> None:
    """③ 公開中の索引 `src`（読むだけ）の入れ替える文書の古い断片のうち、ベクトルを持ち・本文だけで引ける断片について、
    どの文書の新しい断片も、入れ替えないほかの文書も使っていないキャッシュのキーを `plan.drop_keys` へためる（同じ ID で本文だけ変わった断片も拾う）。
    ① 走査ではキーと断片の ID だけを控える ② 控えたキーが `_KEY_CHECK_MAX` を超えたら、そこで走査をやめて何も消さない ③ 控えた ID の本文を `_KEY_CHECK_BATCH` 件ずつ読み直して、ほかの文書が使っていないか確かめる
    守ること: 走査（scroll）の途中に、断片ごとの問い合わせを挟まない。
    """
    cand: dict = {}

    def keys_page(page: list) -> bool:
        for h in page:
            src_doc = h.get("_source") or {}
            text = src_doc.get("text")
            if src_doc.get("vector_text") or not isinstance(text, str):
                continue  # まとまりの文字は本文の索引で同じものを確かめられない＝キーを残す
            k = embed_cache._chunk_key(ec, text)
            if k not in plan.keys:
                cand.setdefault(k, h["_id"])
                if len(cand) > _KEY_CHECK_MAX:
                    return True
        return False

    rels = [d.rel for d in plan.docs]
    if any(_scroll_each(src, _doc_query(rel, vectors=True), ["text", "vector_text"], keys_page) for rel in rels):
        _log.info("es_index: 変わった断片が多いため、埋め込みのキャッシュの掃除を飛ばしました（次の全体の更新で掃除されます）: 断片 %d 件以上", len(cand))
        return
    items = sorted(cand.items())
    drop: list = []
    for s in range(0, len(items), _KEY_CHECK_BATCH):
        batch = items[s:s + _KEY_CHECK_BATCH]
        texts = _texts_by_id(src, [i for _k, i in batch])
        drop.extend(k for k, i in batch if isinstance(texts.get(i), str) and not _text_used_elsewhere(src, rels, texts[i]))
    plan.drop_keys = drop


def _delete_old(idx: str, ids: list) -> str | None:
    """④ 古い断片を複製から消す（`_ES_BULK_BATCH_MAX_DOCS` 件ずつ・最後に refresh）。失敗なら理由。"""
    step = bulk._ES_BULK_BATCH_MAX_DOCS
    for s in range(0, len(ids), step):
        payload = "".join(json.dumps({"delete": {"_id": i}}) + "\n" for i in ids[s:s + step])
        path = f"/{idx}/_bulk" + ("?refresh=true" if s + step >= len(ids) else "")
        try:
            res = base._req("POST", path, payload, ndjson=True)
        except Exception as e:
            return bulk.OVERLOADED if base.overloaded(e) else "bulk_failed"
        if res.get("errors"):
            return bulk.OVERLOADED if bulk.overloaded_items(res) else "bulk_errors"
    return None


def _verify(world: str, idx: str, content_sig: str, plan: _Plan, expect_total: int) -> str | None:
    """④ 複製の件数の印を直し、書き込み禁止にして全体と文書ごとの数を確かめる。1 つでも合わない・読めなければ `verify_failed`。"""
    n = indices.count(world, idx)
    meta = indices._index_meta(world, idx)
    if n is None or meta is None:
        return "meta_update_failed"
    if meta.get("content_sig") == content_sig and meta.get("doc_count") != n:
        try:
            base._req("PUT", f"/{idx}/_mapping", {"_meta": {**meta, "doc_count": n}})
        except Exception:
            return "meta_update_failed"
    if not es_publish.set_write_block(idx, True):
        return "verify_failed"
    try:
        base._req("POST", f"/{idx}/_refresh")
    except Exception:
        return "verify_failed"
    if indices.count(world, idx) != expect_total:
        return "verify_failed"
    for doc in plan.docs:
        if (_count(idx, _doc_query(doc.rel)), _count(idx, _doc_query(doc.rel, vectors=True))) != (len(doc.new_ids), doc.vectors):
            return "verify_failed"
    plan.total = expect_total
    return None


def _stamp(world: str, idx: str, content_sig: str, row: ReplaceRow) -> str | None:
    """④ 複製 `idx` の `_meta` に、今の署名・実件数・取り込みの番号・設定の値を刻み、読み直して確かめる。だめなら `meta_update_failed`。"""
    if failure := freshness._confirm_content_sig(world, content_sig, idx, row=row):
        return failure
    meta = indices._index_meta(world, idx) or {}
    if meta.get("content_sig") != content_sig or meta.get("ingest_no") != row.ingest_no:
        return "meta_update_failed"
    return None


def _fill_clone(world: str, src: str, idx: str, ec, content_sig: str, plan: _Plan, *, stamp: ReplaceRow | None = None) -> str | None:
    """③④ 複製 `idx` の中で渡した文書だけを入れ替え、公開してよいか確かめる。失敗なら理由。`src`（公開中の索引）は読むだけ。
    `stamp` を渡すと、確かめる前に複製の `_meta` へ今の署名と取り込みの番号を刻む（資料フォルダの更新の部分更新）。
    """
    total_before = indices.count(world, idx)
    if total_before is None:
        return "count_failed"
    for doc in plan.docs:
        old_n = _count(idx, _doc_query(doc.rel))
        if old_n is None:
            return "count_failed"
        doc.old_n = old_n
    err = _send_new(world, idx, ec, plan)
    if err:
        return err
    try:
        stale = [i for doc in plan.docs for i in _stale_ids(idx, doc)]
        if ec is not None:
            _unused_keys(src, ec, plan)
    except Exception:
        return "search_failed"
    err = _delete_old(idx, stale) if stale else None
    if err:
        return err
    plan.deleted = len(stale)
    if stamp is not None and (err := _stamp(world, idx, content_sig, stamp)):
        return err
    return _verify(world, idx, content_sig, plan,
                   total_before - sum(d.old_n for d in plan.docs) + sum(len(d.new_ids) for d in plan.docs))


def _build_clone(world: str, src: str, ec, content_sig: str, plan: _Plan, *, stamp: ReplaceRow | None = None,
                 stop_point: bool = False) -> tuple:
    """②〜④ 公開中の索引 `src` を複製し、複製の中で渡した文書を入れ替えて確かめる。`(複製の名前, None)`、止まったら複製を捨てて `(None, 失敗の名前)`。
    この間に ES が 429 で断った要求があれば、失敗の名前は `bulk.OVERLOADED`。`stop_point` なら確かめた後（公開の前）に止める要求を確かめる。
    """
    with bulk.watch_refusals() as refused:
        new_idx = _clone(world, src)
        if new_idx is None:
            return None, refused.name("clone_failed")
        try:
            err = _fill_clone(world, src, new_idx, ec, content_sig, plan, stamp=stamp)
            if stop_point and not err:
                checkpoints._stop_point()
        except BaseException:
            es_publish.discard_building(world)
            raise
    if err:
        es_publish.discard_building(world)
        return None, refused.name(err)
    return new_idx, None


def _swap_in(world: str, new_idx: str, row: ReplaceRow) -> str | None:
    """⑤ 別名を複製へ切り替える。切り替わった（`ACTIVATED`）なら None・それ以外は error 名。
    ES が断ったときだけ複製を捨てる（この間に ES が 429 で断った要求があれば `bulk.OVERLOADED`）。
    確かめられないとき（`UNKNOWN`）と例外のときは複製も元の索引も消さない（次の回の `drop_stale_physicals` が決着を付ける）。
    """
    try:
        with bulk.watch_refusals() as refused:
            state = es_publish.activate_index(world, new_idx, row=row)
    except BaseException:
        indices._building.pop(world, None)
        raise
    if state == es_publish.ACTIVATED:
        return None
    if state == es_publish.NOT_ACTIVATED:
        es_publish.discard_building(world)
        return refused.name("alias_swap_failed")
    return "alias_swap_unknown"


def _tidy_after_swap(world: str, idx: str, ec, plan: _Plan) -> None:
    """⑥ 切り替えの後の片付け（失敗しても成功のまま）。複製の書き込み禁止を外し、使われなくなった埋め込みのキャッシュのキーを消す。"""
    if not es_publish.set_write_block(idx, False):
        _log.warning("es_index: 入れ替えた索引の書き込み禁止を外せませんでした（次の足し直しで外します）: %s", idx)
    if plan.drop_keys and not embedding_choice.deferred():
        try:
            embed_cache._embed_cache_delete_keys(world, plan.drop_keys)
        except Exception:
            _log.warning("es_index: 使われなくなった埋め込みのキャッシュを消せませんでした: world=%s", world)


def _record_marks(world: str, src: str, idx: str, plan: _Plan, row: ReplaceRow, *, reset_failures: bool = False) -> None:
    """⑥ 控えが公開していた索引 `src` を表していれば、入れ替えた文書の控えを書き、控えを `idx` へ移す（書けなくても成功のまま）。"""
    changed = {d.rel: d.entry for d in plan.docs if d.entry is not None}
    removed = [d.rel for d in plan.docs if d.entry is None]
    try:
        es_marks.write_changed(world, src, idx, changed, removed, reset_failures=reset_failures, row=row)
    except Exception:
        _log.warning("es_index: 部分更新の控えを書けませんでした（次の更新は全体を作り直します）: world=%s", world, exc_info=True)


def replace_documents(world: str, docs: list, *, row: ReplaceRow, content_sig: str, res_map: dict | None = None) -> dict:
    """渡した文書（`(rel, 原本の Path)` の並び）の断片だけを、1 回の複製の中でまとめて入れ替える。公開中の索引には書かず、複製の中で入れ替えて確かめてから別名を切り替える。
    設計: docs/design/rag.md「失敗した資料のやり直し」・「OCR（非同期・隔離ワーカー）」
    ① 前の回の残り（切り替えの決着・公開していない索引・公開中の索引の書き込み禁止）を片付けてから、索引・署名・埋め込みの素性・空きを確かめる
    　（公開中の索引には断片を書かない）
    ② 公開中の索引を複製する ③ 複製の中で、文書を 1 件ずつ読んで新しい断片を送り（送る単位の前ごとに空きを確かめる）、新しい側に無い古い断片を消す
    ④ 複製の全体と文書ごとの件数を確かめ、書き込み禁止にする ⑤ 別名を複製へ切り替える（古い索引はここで消える）
    ⑥ 使われなくなった埋め込みのキャッシュのキーを消し、複製の書き込み禁止を外し、ES の部分更新の控えを入れ替えた文書の分だけ書き直す
    ②〜④で止まったら複製を捨てる（公開中の索引は古い断片のまま）。1 文書でも読めない・確かめが合わなければ全体を失敗にする。⑤の結果が確かめられないときは両方残す。
    取り込みの run の中で空きが足りなければ `background.LowDiskStop` を呼び出し元へ通す（一般の失敗にしない）。
    返値 `{available, error?, chunks, deleted, embedded, reused, doc_count}`（`chunks` は渡した文書の断片の数の合計・`doc_count` は索引全体）。
    `res_map`（重要度の解決結果）が渡されれば、資料フォルダの木を歩かずにそれを断片へ焼き込む。
    守ること: 公開中の索引へ断片を書かない・消さない。切り替えを送った後は複製を消さない。
    """
    ec, plan, src, err = _prepare(world, docs, row, content_sig, res_map)
    if err:
        return err
    new_idx, err_name = _build_clone(world, src, ec, content_sig, plan)
    if err_name:
        return _fail(err_name)
    err_name = _swap_in(world, new_idx, row)
    if err_name:
        return _fail(err_name)
    _tidy_after_swap(world, new_idx, ec, plan)
    _record_marks(world, src, new_idx, plan, row)
    return {"available": True, "chunks": plan.chunks, "deleted": plan.deleted, "embedded": plan.embedded,
            "reused": plan.reused, "doc_count": plan.total}
