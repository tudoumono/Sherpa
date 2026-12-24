"""Infinity の作り直しで、遅い要求が 1 本あっても後ろのまとまりを送り続ける試験。
入口は `build.index_world`。偽物は `test_infinity_embedding` と同じ（設定の保存先・HTTP を開く所・ES だけ）。
"""
from __future__ import annotations

import io
import json
import threading
import urllib.error
from concurrent.futures import Future
from types import SimpleNamespace

import pytest
from test_embed_keep import _sent, _vec
from test_infinity_embedding import NEW, W, _build, _ec, _slot, env  # noqa: F401

from sherpa import corpus_docs, doc_text, embed_config, embeddings, infinity_checks, llm
from sherpa.es import build, checkpoints, embed_ahead, embed_cache, embed_fill, embed_keep
from sherpa.ingest import background
from sherpa.publication import binding

# まとまりは 2 件・1 要求の本文も 2 件。冷えたキャッシュの最初のまとまり（本文00・01）を塞ぐ。
HEAD = "本文00"
LIMIT = 6   # 並列 2 × 件数 5 のときに処理待ちにできるまとまりの数
AHEAD = {f"本文{i:02d}" for i in range(2, 2 * LIMIT)}


@pytest.fixture
def many(env, monkeypatch):  # noqa: F811
    env.system.update(embed_parallel=2, embed_batch_size=5)
    r = SimpleNamespace(env=env, texts={f"d{i:02d}.md": f"本文{i:02d}" for i in range(24)}, bodies=[], active=0, peak=0,
                        on_head=lambda: None, on_request=lambda texts: None, fail=None, slot=env.slots["standby"])
    monkeypatch.setattr(corpus_docs, "world_documents",
                        lambda w, **kw: [{"name": n, "rel": n, "ext": ".md", "branch": "office"} for n in sorted(r.texts)])
    monkeypatch.setattr(doc_text, "read_world_doc_text", lambda w, d: r.texts[d["name"]])
    r.changed = threading.Condition()
    send = llm.urlopen_no_redirect

    def gated(request, timeout=None):
        texts = json.loads(request.data)["input"]
        with r.changed:
            r.active += 1
            r.peak = max(r.peak, r.active)
            r.bodies.extend(texts)
            r.changed.notify_all()
        try:
            if HEAD in texts:
                r.on_head()
            r.on_request(texts)
            with r.changed:   # 偽の接続先は 1 要求ずつ答える（途中で中身の違うモデルに替わる要求を作らない）
                if r.fail in texts:
                    raise urllib.error.HTTPError(request.full_url, 503, "", {}, io.BytesIO())
                return send(request, timeout)
        finally:
            with r.changed:
                r.active -= 1

    monkeypatch.setattr(llm, "urlopen_no_redirect", gated)
    return r


def _wait_ahead(r) -> bool:
    """先頭の要求を塞いだまま、先読みの上限までの本文が届くのを待つ。"""
    with r.changed:
        return r.changed.wait_for(lambda: AHEAD <= set(r.bodies), timeout=3)


def _cached(r) -> dict:
    with binding.select(W, r.slot):
        ec = embed_config.cfg(probe=False)
        keys = {embed_cache._chunk_key(ec, t): t for t in set(r.texts.values())}
        return {keys[k]: v for k, v in embed_cache._lookup_local(W, list(keys), 4, in_use=False).items()}


def _expected(texts, flavor=1) -> dict:
    return {t: embeddings.quantize_vector(_vec(t, 4, flavor)) for t in texts}


def _put(slot, texts, *, mark: bool) -> None:
    """`slot` の側のキャッシュに `texts` のベクトルを置く。`mark` なら宛先の印も書く。"""
    with binding.select(W, slot):
        ec = embed_config.cfg(probe=False)
        embed_cache._embed_cache_write_batch(W, {embed_cache._chunk_key(ec, t): _vec(t, 4, 1) for t in texts})
        if mark:
            embed_keep.write_target(W, ec, list(_expected(embed_keep.REF_TEXTS).values()))


def test_blocked_head_does_not_stop_the_following_groups(many, monkeypatch):
    seen = {}
    writers = set()
    write = embed_cache._embed_cache_write_batch

    def on_head():
        seen["crossed"] = _wait_ahead(many)
        seen["bodies"] = set(many.bodies)

    def record(*args, **kw):
        writers.add(threading.get_ident())
        return write(*args, **kw)

    many.on_head = on_head
    monkeypatch.setattr(embed_cache, "_embed_cache_write_batch", record)
    assert _build(many.slot).get("error") is None
    assert seen["crossed"]
    assert not seen["bodies"] & {f"本文{i:02d}" for i in range(2 * LIMIT, 24)}   # 先読みは上限で止まる
    assert many.peak <= 2 and writers == {threading.get_ident()}
    assert sorted(_sent(many.env)) == sorted(many.texts.values())
    bodies = many.env.es["B"].published_bodies()
    assert len(bodies) == 24
    for body in bodies:
        assert body["embedding"] == embeddings.vector_to_es_bytes(_vec(body["text"], 4, 1))


def test_text_repeated_in_waiting_groups_is_sent_once(many):
    many.texts.update({f"d{i:02d}.md": "重複する文" for i in (7, 9, 12, 20)})
    arrived = []

    def on_head():
        with many.changed:
            arrived.append(many.changed.wait_for(lambda: {"本文08", "本文11"} <= set(many.bodies), timeout=3))

    many.on_head = on_head
    result = _build(many.slot)
    assert result.get("error") is None and "vectors_missing" not in result
    assert arrived == [True]
    assert sorted(_sent(many.env)) == sorted(set(many.texts.values()))


def test_keys_are_computed_and_looked_up_once_before_the_independent_second_pass(many, monkeypatch):
    made, looked, first_pass = [], [], []
    chunk_key, lookup, bulk_pass = embed_cache._chunk_key, embed_cache._embed_cache_lookup_batch, build._bulk_pass

    def make(ec, text):
        made.append(text)
        return chunk_key(ec, text)

    def look(world, keys, *args, **kw):
        looked.extend(keys)
        return lookup(world, keys, *args, **kw)

    def second_pass(*args, **kw):
        first_pass.append((sorted(made), sorted(looked)))
        made.clear()
        looked.clear()
        return bulk_pass(*args, **kw)

    monkeypatch.setattr(embed_cache, "_chunk_key", make)
    monkeypatch.setattr(embed_cache, "_embed_cache_lookup_batch", look)
    monkeypatch.setattr(build, "_bulk_pass", second_pass)
    ec = _ec(many.slot)

    def keys_of(texts):
        with binding.select(W, many.slot):
            return sorted(chunk_key(ec, t) for t in texts)

    texts = sorted(many.texts.values())
    assert _build(many.slot).get("error") is None
    assert first_pass.pop() == (texts, keys_of(texts))
    assert sorted(made) == texts and sorted(looked) == keys_of(texts)   # Pass2 は自分でもう一度確かめる

    many.texts["d04.md"] = "更新した文"
    texts = sorted(many.texts.values())
    for seen in (made, looked, many.env.ok_texts):
        seen.clear()
    result = _build(many.slot)
    assert result.get("error") is None and "vectors_missing" not in result
    assert (result["reused"], result["embedded"]) == (23, 1) and _sent(many.env) == ["更新した文"]
    # 宛先を確かめる前に当たった最初のまとまりだけは、確かめる時に引き直す
    assert first_pass.pop() == (texts, sorted(keys_of(texts) + keys_of([HEAD, "本文01"])))
    assert sorted(made) == texts and sorted(looked) == keys_of(texts)


def test_text_shared_with_a_failed_waiting_group_is_looked_up_again_and_sent(many):
    """先頭のまとまりが文のせいで失敗したら、重なる文は「ある」とみなさず、後ろのまとまりで取り直す。"""
    many.texts.update({"d01.md": "重複する文", "d05.md": "重複する文"})
    arrived = []

    def on_head():
        with many.changed:
            arrived.append(many.changed.wait_for(lambda: "本文04" in many.bodies, timeout=3))
        raise urllib.error.HTTPError("https://gpu.internal", 400, "", {}, io.BytesIO())

    many.on_head = on_head
    result = _build(many.slot)
    assert all(arrived) and arrived and result.get("error") is None
    assert result["vectors_missing"] == 1   # 受け付けられない先頭の文だけ
    assert _sent(many.env).count("重複する文") == 1
    assert _cached(many) == _expected(set(many.texts.values()) - {HEAD})
    lost = [b["text"] for b in many.env.es["B"].published_bodies() if "embedding" not in b]
    assert lost == [HEAD]


@pytest.mark.parametrize("failed", [[HEAD, "本文01"], ["本文08", "本文09"]])
def test_failure_in_one_group_stops_the_swap_and_can_be_retried(many, failed):
    many.on_head = lambda: _wait_ahead(many)
    many.fail = failed[0]
    assert _build(many.slot)["error"] == "embedding_incomplete"
    assert many.env.es["B"].created == []
    kept = set(many.texts.values()) - set(failed)
    assert _cached(many) == _expected(kept)
    many.fail = None
    many.env.ok_texts.clear()
    assert _build(many.slot).get("error") is None
    assert sorted(_sent(many.env)) == failed


def test_nothing_is_sent_when_the_free_space_is_low(many, monkeypatch):
    def low(world):
        raise background.LowDiskStop(1)

    monkeypatch.setattr(checkpoints, "_space_point", low)
    with pytest.raises(background.LowDiskStop):
        _build(many.slot)
    assert many.env.sent == []


def test_model_replaced_in_a_following_group_is_not_mixed(many):
    many.env.swap_on = "本文08"
    assert _build(many.slot)["error"] == "embed_model_mismatch"
    assert many.env.es["B"].created == [] and many.active == 0
    cached = _cached(many)
    assert cached == _expected(cached) and "本文08" not in cached
    many.env.swap_on, many.env.flavor[NEW] = None, 1
    assert _build(many.slot).get("error") is None


def test_stop_cancels_waiting_requests_and_records_what_was_sent(many, monkeypatch):
    stop = threading.Event()

    def on_head():
        _wait_ahead(many)
        stop.set()

    def stop_point():
        if stop.is_set():
            raise background.StopRequested()

    many.on_head = on_head
    monkeypatch.setattr(checkpoints, "_stop_point", stop_point)
    with pytest.raises(background.StopRequested):
        _build(many.slot)
    assert many.active == 0 and many.env.es["B"].created == [] and "本文23" not in many.bodies
    assert sum(kw["calls"] for args, kw in many.env.usage if args[0] == "embed") == len(many.env.sent)
    stop.clear()
    many.on_head = lambda: None
    assert _build(many.slot).get("error") is None and _cached(many) == _expected(many.texts.values())


@pytest.mark.parametrize("graph_failed", [False, True])
def test_stop_request_while_waiting_for_the_head_cancels_queued_texts(many, monkeypatch, graph_failed):
    """本物の停止要求を使う: 主スレッドが先頭の応答を待つ間に立てても、送信のスレッドが次の本文を送らない。"""
    monkeypatch.setattr(background, "_stop_event", threading.Event())
    monkeypatch.setattr(checkpoints, "_space_point", lambda world: None)   # 実機のディスクの空きに左右されない
    collecting, chat, graph = threading.Event(), [], Future()
    collect, other = embed_fill._Sending.collect, _ec(many.slot)

    def note(sending, metrics):
        collecting.set()
        return collect(sending, metrics)

    def on_head():
        assert collecting.wait(3)
        with many.changed:
            assert many.changed.wait_for(lambda: "本文02" in many.bodies, timeout=3)
        if graph_failed:
            graph.set_result(ConnectionError())
        background.request_stop()
        thread = threading.Thread(target=lambda: chat.append(embeddings.embed(["別の質問"], other)))
        thread.start()
        thread.join(3)
        with many.changed:   # 直す前は、先頭を待つ間に残りの本文が届く
            many.changed.wait_for(lambda: AHEAD <= set(many.bodies), timeout=0.3)

    def on_request(texts):
        if "本文02" in texts:   # 2 本目も送信中のまま停止要求を受ける
            background._stop_event.wait(3)

    many.on_head, many.on_request = on_head, on_request
    monkeypatch.setattr(embed_fill._Sending, "collect", note)
    background.bind_run(1)
    try:
        with checkpoints.watch_graph(graph), pytest.raises(background.StopRequested):
            _build(many.slot)
        assert background.stop_requested() and chat and chat[0]   # 取り込み以外のスレッドの送信は続く
        assert {t for t in many.bodies if t.startswith("本文")} == {HEAD, "本文01", "本文02", "本文03"}
        assert many.active == 0 and many.env.es["B"].created == []
        assert sum(kw["calls"] for args, kw in many.env.usage if args[0] == "embed") == len(many.env.sent) == 4
        background._stop_event.clear()
        many.on_head, many.on_request = lambda: None, lambda texts: None
        assert _build(many.slot).get("error") is None and _cached(many) == _expected(many.texts.values())
    finally:
        background.unbind_run()


def test_stop_before_the_first_save_leaves_no_copied_vectors_to_mix(many, monkeypatch):
    many.env.slots["live"] = _slot("A", NEW)
    _put(many.env.slots["live"], many.texts.values(), mark=True)
    reached = []

    def on_head():
        with many.changed:
            many.changed.wait_for(lambda: reached, timeout=3)

    def stop(sending, metrics):   # 先頭の応答を受け取る所で止まる
        with many.changed:
            reached.append(True)
            many.changed.notify_all()
        raise background.StopRequested()

    many.on_head = on_head
    with monkeypatch.context() as m:
        m.setattr(embed_fill._Sending, "collect", stop)
        with pytest.raises(background.StopRequested):
            _build(many.slot)
    assert reached and _cached(many) == {}
    many.env.flavor[NEW] = 0   # 再試行までの間に、同じ名前で中身が替わった
    assert _build(many.slot).get("error") is None
    assert _cached(many) == _expected(many.texts.values(), 0)


def test_stop_while_the_model_is_checked_sends_no_document_text(many, monkeypatch):
    def stop_point():
        if many.bodies:
            raise background.StopRequested()

    monkeypatch.setattr(checkpoints, "_stop_point", stop_point)
    with pytest.raises(background.StopRequested):
        _build(many.slot)
    assert many.bodies == list(embed_keep.REF_TEXTS)


def test_stop_request_while_reading_the_live_index_sends_no_text_for_the_comparison(many, monkeypatch):
    """印もキャッシュも無く、公開中の索引の本文でモデルを照合する回。照合の送信も、本物の停止要求で止まる。"""
    many.env.system["embed_batch_size"] = 1
    assert _build(many.slot).get("error") is None
    with binding.select(W, many.slot):
        embed_cache._delete_embed_cache(W)
    monkeypatch.setattr(background, "_stop_event", threading.Event())
    monkeypatch.setattr(checkpoints, "_space_point", lambda world: None)   # 実機のディスクの空きに左右されない
    es, sampled = many.env.es["B"], []
    search = es._search

    def stop_in_search(body):
        found = search(body)
        if "knn" not in body and not sampled:
            sampled.extend(h["_source"]["text"] for h in found["hits"]["hits"])
            background.request_stop()
        return found

    monkeypatch.setattr(es, "_search", stop_in_search)
    published = es.pub_name
    many.bodies.clear()
    background.bind_run(1)
    try:
        with pytest.raises(background.StopRequested):
            _build(many.slot)
        assert len(sampled) == 3 and many.bodies == [] and es.pub_name == published
        background._stop_event.clear()
        assert _build(many.slot).get("error") is None and _cached(many) == _expected(many.texts.values())
    finally:
        background.unbind_run()


@pytest.mark.parametrize("in_worker", [False, True])
def test_stop_request_while_rereading_settings_sends_nothing_more(many, monkeypatch, in_worker):
    """送る直前の設定の読み直しを待つ間に停止要求が来た回。取り込みのスレッド（決まった文）でも送信のスレッド（本文）でも送らず、計量もしない。"""
    monkeypatch.setattr(background, "_stop_event", threading.Event())
    monkeypatch.setattr(checkpoints, "_space_point", lambda world: None)   # 実機のディスクの空きに左右されない
    fresh, stopped = infinity_checks.fresh_settings, []

    def stop_while_reading(**limits):
        system = fresh(**limits)
        if threading.current_thread().name.startswith("embed-ahead") == in_worker:
            stopped.append(True)
            background.request_stop()
        return system

    background.bind_run(1)
    try:
        with monkeypatch.context() as m:
            m.setattr(infinity_checks, "fresh_settings", stop_while_reading)
            with pytest.raises(background.StopRequested):
                _build(many.slot)
        assert stopped and many.bodies == (list(embed_keep.REF_TEXTS) if in_worker else [])
        assert many.active == 0 and many.env.es["B"].created == []
        assert sum(kw["calls"] for args, kw in many.env.usage if args[0] == "embed") == len(many.env.sent) == int(in_worker)
        background._stop_event.clear()
        assert _build(many.slot).get("error") is None and _cached(many) == _expected(many.texts.values())
    finally:
        background.unbind_run()


@pytest.mark.parametrize("side", ["own", "other"])
def test_cached_group_after_a_failed_head_is_not_checked_beside_other_requests(many, monkeypatch, side):
    hits = ["本文02", "本文03"]
    if side == "other":
        many.env.slots["live"] = _slot("A", NEW)
    _put(many.slot if side == "own" else many.env.slots["live"], hits, mark=side == "other")
    collecting, beside = [], []
    collect = embed_fill._Sending.collect

    def note(sending, metrics):
        with many.changed:
            collecting.append(True)
            many.changed.notify_all()
        return collect(sending, metrics)

    def on_request(texts):
        with many.changed:
            if HEAD in texts:
                many.changed.wait_for(lambda: collecting, timeout=3)
            elif hits[0] in texts:   # 照合（別の側の分は、印が無いうちは通常の送信）
                beside.append(many.active - 1)
                many.changed.notify_all()
            elif "本文04" in texts:
                many.changed.wait_for(lambda: beside, timeout=3)

    many.on_request, many.fail = on_request, HEAD
    monkeypatch.setattr(embed_fill._Sending, "collect", note)
    assert _build(many.slot)["error"] == "embedding_incomplete"
    assert beside == [0] and many.peak <= 2
    assert _cached(many) == _expected(set(many.texts.values()) - {HEAD, "本文01"})


@pytest.mark.parametrize("provider, parallel", [("ollama", 4), ("openai", 4), ("infinity", 1)])
def test_other_providers_and_serial_sending_are_processed_as_received(provider, parallel):
    done = []
    run = SimpleNamespace(ec={"provider": provider, "parallel": parallel}, measure={}, elapsed_ms=0.0)
    guard = embed_fill._EmbedGuard(W)
    ahead = embed_ahead.Ahead(W, run, guard, lambda buf, **kw: done.append((buf, kw)) or True)
    for i in range(3):
        assert ahead.put([str(i)]) and done[-1] == ([str(i)], {})
    ahead.close()
