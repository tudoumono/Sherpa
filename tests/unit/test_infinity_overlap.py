"""Infinity の作り直しで、最後の埋め込みを待つ間に ES への書き込みを先に進める試験。
入口は `build.index_world`。偽物は `test_infinity_ahead` と同じ（設定の保存先・HTTP を開く所・ES だけ）。
"""
from __future__ import annotations

import copy
import io
import sqlite3
import threading
import urllib.error

import pytest
from test_embed_keep import _sent, _vec
from test_infinity_ahead import _cached, _expected, many  # noqa: F401
from test_infinity_embedding import NEW, W, _build, env  # noqa: F401

from sherpa import corpus_docs, embeddings
from sherpa.es import base, build, bulk, checkpoints, embed_cache, indices
from sherpa.ingest import background, text_kind
from sherpa.publication import binding
from tests._replace_row import offline_row

TAIL = "本文22"   # 最後のまとまり（本文22・23）


@pytest.fixture
def lapped(many, monkeypatch):  # noqa: F811
    """最後のまとまりの応答を、ES に最初の bulk が届くまで待たせる。`arrived` に、待ち切れたかを残す。"""
    r = many
    r.es, r.arrived, r.bulked, r.bulk_active, r.discarded = r.env.es["B"], [], [], 0, []
    r.on_bulk = lambda: None
    http = base._http

    def spy(method, path, body, ndjson, timeout):
        if "_bulk" not in path:
            return http(method, path, body, ndjson, timeout)
        with r.changed:
            r.bulk_active += 1
            r.bulked.append(path)
            r.changed.notify_all()
        try:
            r.on_bulk()
            with r.changed:
                return http(method, path, body, ndjson, timeout)
        finally:
            with r.changed:
                r.bulk_active -= 1

    def on_request(texts):
        if TAIL in texts:
            with r.changed:
                r.arrived.append(r.changed.wait_for(lambda: bool(r.bulked), timeout=3))

    def discard(world):
        name = indices._building.pop(world, None)
        if name is not None:
            r.discarded.append((name, r.bulk_active))

    r.on_request = on_request
    monkeypatch.setattr(base, "_http", spy)
    monkeypatch.setattr(build, "_discard_building", discard)
    monkeypatch.setattr(build, "_OVERLAP_MIN_CHUNKS", 4)
    return r


def _publish_previous(r) -> tuple:
    """別の本文で 1 回公開しておく。返値は公開中の索引の `(名前, 印)`。"""
    texts, r.texts = r.texts, {name: f"前の{text}" for name, text in r.texts.items()}
    assert _build(r.slot).get("error") is None
    r.texts = texts
    r.bulked.clear()
    r.env.ok_texts.clear()
    return r.es.pub_name, copy.deepcopy(r.es.published)


def _assert_all_published(r) -> None:
    bodies = r.es.published_bodies()
    assert sorted(b["text"] for b in bodies) == sorted(r.texts.values())
    for body in bodies:
        assert body["embedding"] == embeddings.vector_to_es_bytes(_vec(body["text"], 4, 1))


def test_bulk_reaches_es_before_the_last_embedding_answers(lapped):
    shown = []
    with binding.select(W, lapped.slot):
        result = build.index_world(W, content_sig="sig", row=offline_row(W), progress=lambda done, total: shown.append(done))
    assert result.get("error") is None and "vectors_missing" not in result
    assert lapped.arrived == [True]
    assert len(lapped.es.created) == 1 and lapped.es.published["embed_refs"] and lapped.discarded == []
    assert [path.endswith("?refresh=true") for path in lapped.bulked] == [False] * 11 + [True]
    _assert_all_published(lapped)
    split = shown.index(0)   # Pass1 の目盛りが終わってから、Pass2 の目盛りを出す
    assert shown[:split] == list(range(1, 25)) and shown[split:] == sorted(shown[split:]) and shown[-1] == 24


@pytest.mark.parametrize("failure", ["destination", "model", "cache", "vectors", "stop"])
def test_failure_after_the_first_bulk_discards_only_the_new_index(lapped, monkeypatch, failure):
    r = lapped
    before = _publish_previous(r)
    closing, stop, broken = threading.Event(), threading.Event(), threading.Event()
    drain, live_add, on_request = bulk._StreamingBulkSender.drain, embed_cache._live_keys_add, r.on_request
    save = embed_cache._embed_cache_write_batch

    def note_drain(sender):
        closing.set()
        return drain(sender)

    def add(world, keys):
        if failure == "cache" and broken.is_set():
            raise OSError("disk")
        return live_add(world, keys)

    def save_once_broken(*args, **kw):
        if failure == "vectors" and broken.is_set():
            broken.clear()   # 失敗は 1 回だけ（後ろの書き込みは通る）
            raise OSError("disk")
        return save(*args, **kw)

    def at_tail(texts):
        on_request(texts)
        if TAIL in texts and failure in ("stop", "cache", "vectors"):
            (stop if failure == "stop" else broken).set()

    def stop_point():
        if stop.is_set():
            raise background.StopRequested()

    monkeypatch.setattr(bulk._StreamingBulkSender, "drain", note_drain)
    monkeypatch.setattr(embed_cache, "_live_keys_add", add)
    monkeypatch.setattr(embed_cache, "_embed_cache_write_batch", save_once_broken)
    monkeypatch.setattr(checkpoints, "_stop_point", stop_point)
    r.on_request = at_tail
    first = threading.Lock()
    r.on_bulk = lambda: first.acquire(blocking=False) and closing.wait(3)   # 最初の bulk は、送り手を閉じ始めるまで飛行中のまま
    r.fail = TAIL if failure == "destination" else None
    r.env.swap_on = TAIL if failure == "model" else None
    if failure == "stop":
        with pytest.raises(background.StopRequested):
            _build(r.slot)
    else:
        assert _build(r.slot).get("error") == {"destination": "embedding_incomplete", "model": "embed_model_mismatch",
                                               "cache": "embed_cache_write_failed",
                                               "vectors": "embed_cache_write_failed"}[failure]
    assert r.arrived and all(r.arrived)
    assert (r.es.pub_name, r.es.published) == before
    assert r.discarded == [(r.es.created[-1], 0)]   # 飛行中の bulk を全部待ってから、作りかけだけを捨てる
    assert r.active == 0 and W not in bulk._senders and W not in indices._building

    r.on_request, r.on_bulk, r.fail, r.env.swap_on = lambda texts: None, lambda: None, None, None
    r.env.flavor[NEW] = 1
    stop.clear()
    broken.clear()
    assert _build(r.slot).get("error") is None and r.es.pub_name != before[0]
    _assert_all_published(r)


def test_unreadable_cache_during_early_sending_keeps_the_published_index(lapped, monkeypatch):
    """先に送る分のキャッシュの読み出しが 1 回だけ失敗しても、ベクトルの欠けた索引を公開しない。"""
    r = lapped
    before = _publish_previous(r)
    flush, read = bulk._flush_doc_group, embed_cache._read_vectors
    flushed, broken = [], threading.Event()

    def flush_first_unreadable(*args):
        flushed.append(1)
        if len(flushed) == 1:
            broken.set()
        try:
            return flush(*args)
        finally:
            broken.clear()

    def read_or_fail(*args):
        if broken.is_set():
            raise sqlite3.OperationalError("disk I/O error")
        return read(*args)

    monkeypatch.setattr(bulk, "_flush_doc_group", flush_first_unreadable)
    monkeypatch.setattr(embed_cache, "_read_vectors", read_or_fail)
    assert _build(r.slot).get("error") == "embedding_incomplete"
    assert flushed and (r.es.pub_name, r.es.published) == before
    assert r.discarded == [(r.es.created[-1], 0)]
    assert r.active == 0 and W not in bulk._senders and W not in indices._building

    r.on_request = lambda texts: None
    result = _build(r.slot)
    assert result.get("error") is None and "vectors_missing" not in result and r.es.pub_name != before[0]
    _assert_all_published(r)


def test_es_failure_keeps_every_embedding_and_the_published_index(lapped):
    r = lapped
    before = _publish_previous(r)

    def refuse():
        raise ConnectionError("down")

    r.on_bulk = refuse
    assert _build(r.slot)["error"] == "bulk_failed"
    assert r.arrived[-1] and (r.es.pub_name, r.es.published) == before and r.discarded == [(r.es.created[-1], 0)]
    assert _cached(r) == _expected(r.texts.values())
    r.on_bulk = lambda: None
    r.env.ok_texts.clear()
    assert _build(r.slot).get("error") is None and _sent(r.env) == []
    _assert_all_published(r)


def test_text_missed_in_a_rejected_group_uses_the_vector_obtained_later(lapped):
    """文のせいで欠けたまとまりからは先に送らない。後ろのまとまりで取れた同じ文のベクトルを使う。"""
    r = lapped
    r.texts.update({"d09.md": "重複する文", "d17.md": "重複する文"})
    on_request = r.on_request

    def reject(texts):
        on_request(texts)
        if "本文08" in texts:
            raise urllib.error.HTTPError("https://gpu.internal", 400, "", {}, io.BytesIO())

    r.on_request = reject
    result = _build(r.slot)
    assert result.get("error") is None and result["vectors_missing"] == 1 and r.arrived == [True]
    assert [b["text"] for b in r.es.published_bodies() if "embedding" not in b] == ["本文08"]


def test_documents_without_embedding_do_not_shift_what_is_sent_early(lapped, monkeypatch):
    r = lapped
    plain = {f"d{i:02d}.md" for i in (0, 1, 2, 7, 23)}   # 埋め込みの対象外（テキスト資料）
    r.texts["d05.md"] = " "
    monkeypatch.setattr(corpus_docs, "world_documents", lambda w, **kw: [
        {"name": n, "rel": n, "ext": ".md", "branch": "office",
         **({"doctype": text_kind.DOCUMENT_DOCTYPE_LABEL} if n in plain else {})} for n in sorted(r.texts)])
    result = _build(r.slot)
    assert result.get("error") is None and "vectors_missing" not in result and r.arrived == [True]
    assert (result["indexed"], result["chunks"], result["embedded"]) == (23, 23, 18)
    assert {b["doc_id"] for b in r.es.published_bodies() if "embedding" not in b} == plain


def test_index_that_cannot_be_prepared_early_is_prepared_after_the_embeddings(lapped, monkeypatch):
    r = lapped
    answers = [False, True]
    monkeypatch.setattr(build, "_drop_stale_physicals", lambda w, **kw: answers.pop(0))
    r.on_request = lambda texts: None
    assert _build(r.slot).get("error") is None
    assert answers == [] and len(r.es.created) == 1
    _assert_all_published(r)
