"""ES 索引の作り直し（エイリアスの付け替え）・停止・ベクトルの無いチャンクの実 ES 検証。

ES 未起動なら SKIP（既存の ES 統合テストと同じ流儀）。文書・埋め込みの送り先は差し替えるが（外部境界）、
ES への操作・SQLite の埋め込みキャッシュ・停止要求の判定は本物を通す。
"""
from __future__ import annotations

import time

import pytest

from sherpa import corpus_docs, doc_text, worlds, embeddings; from sherpa.es import embed_cache, embed_fill, embed_keep, indices, checkpoints, bulk, base as es_base, build, missing_vectors, freshness, search
from sherpa import es_publish
from sherpa.ingest import background
from tests._replace_row import offline_row
from sherpa import scope_sel

_EC = {"provider": "fake", "model": "m", "dim": 3}


def _vec(text: str) -> list:
    return [float(len(text) % 7 + 1), 0.5, 0.25]


@pytest.fixture
def env(monkeypatch, tmp_path):
    if not es_base.available():
        pytest.skip("ES 未起動")
    world = f"alias-rebuild-{tmp_path.name[-8:]}".lower()
    state = {"texts": {}, "embed_calls": [], "embed_fail_calls": set(), "embed_all_fail": False}

    def docs(*a, **k):
        return [{"name": n, "md_path": None, "top_scope": "t", "branch": "office"} for n in state["texts"]]

    monkeypatch.setattr(corpus_docs, "world_documents", docs)
    monkeypatch.setattr(doc_text, "read_world_doc_text", lambda w, d: state["texts"][d["name"]])
    monkeypatch.setattr(worlds, "semantic_dir", lambda w: tmp_path / "semantic")
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: _EC)
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)

    def fake_embed(texts, ec, **kw):
        state["embed_calls"].append(list(texts))
        if state["embed_all_fail"] or len(state["embed_calls"]) in state["embed_fail_calls"]:
            return None
        return [_vec(t) for t in texts]

    monkeypatch.setattr(embeddings, "embed", fake_embed)
    monkeypatch.setattr(embed_fill, "_EMBED_FLUSH_CHUNKS", 3)
    embed_fill._embed_failed_at.clear()
    es_publish.delete_world(world, row=offline_row(world))
    yield world, state
    indices._building.pop(world, None)
    es_publish.delete_world(world, row=offline_row(world))


def _physicals(world):
    return [n for n in indices._concrete_indices(world) if n != es_base._index(world)]


def _hits(world, word):
    return sorted({h["doc_id"] for h in search.search(world, word, k=50, vector=False, scope_paths=scope_sel.ALL)[0]})


def _count_where(world, query):
    return es_base._req("POST", f"/{es_base._index(world)}/_count", {"query": query})["count"]


def _texts(world):
    res = es_base._req("POST", f"/{es_base._index(world)}/_search", {"size": 1000, "query": {"match_all": {}}, "_source": ["text"]})
    return {h["_id"]: h["_source"]["text"] for h in res["hits"]["hits"]}


def _stop_when(monkeypatch, flag):
    monkeypatch.setattr(background, "stop_requested", lambda: flag["on"])


def test_rebuild_keeps_searching_the_old_index_until_the_alias_switch(env, monkeypatch):
    world, st = env
    st["texts"] = {"a.md": "alpha01 本文", "b.md": "alpha01 二つ目"}
    assert build.index_world(world, content_sig="s1", row=offline_row(world))["indexed"] == 2
    old = indices._alias_targets(world)
    assert len(old) == 1 and _hits(world, "alpha01") == ["a.md", "b.md"]

    st["texts"] = {"c.md": "beta02 新しい", "d.md": "beta02 もう一つ"}
    seen = []
    orig = bulk._StreamingBulkSender.send_group

    def spy(self, ids, bodies, vec_by_idx):
        seen.append((_hits(world, "alpha01"), _hits(world, "beta02"), len(_physicals(world))))
        return orig(self, ids, bodies, vec_by_idx)

    monkeypatch.setattr(bulk._StreamingBulkSender, "send_group", spy)
    build.index_world(world, content_sig="s2", row=offline_row(world))
    assert seen == [(["a.md", "b.md"], [], 2)]                   # 作り直しの間は古い索引が答える（新旧 2 つの物理索引が並ぶ）
    assert _hits(world, "alpha01") == [] and _hits(world, "beta02") == ["c.md", "d.md"]
    new = indices._alias_targets(world)
    assert len(new) == 1 and new != old and _physicals(world) == new  # 古い物理索引は消える
    assert indices._index_meta(world)["content_sig"] == "s2"


def test_stop_in_pass1_leaves_alias_old_index_and_markers_untouched(env, monkeypatch):
    world, st = env
    st["texts"] = {f"o{i}.md": f"old03 n{i}" for i in range(2)}
    build.index_world(world, content_sig="s1", row=offline_row(world))
    old = indices._alias_targets(world)
    st["texts"] = {f"d{i}.md": f"new04 t{i}" for i in range(10)}
    flag = {"on": False}
    _stop_when(monkeypatch, flag)
    base = embeddings.embed

    def embed_then_stop(texts, ec, **kw):
        flag["on"] = len(st["embed_calls"]) >= 1               # 2 つ目のまとまりの前で止まる
        return base(texts, ec, **kw)

    monkeypatch.setattr(embeddings, "embed", embed_then_stop)
    with pytest.raises(background.StopRequested):
        build.index_world(world, content_sig="s2", row=offline_row(world))
    assert indices._alias_targets(world) == old and _physicals(world) == old
    assert _hits(world, "old03") == ["o0.md", "o1.md"]
    assert indices._index_meta(world)["content_sig"] == "s1"          # 確定していない
    assert indices._building == {}


def test_stop_in_pass2_discards_the_building_index(env, monkeypatch):
    world, st = env
    st["texts"] = {"o.md": "old05"}
    build.index_world(world, content_sig="s1", row=offline_row(world))
    old = indices._alias_targets(world)
    st["texts"] = {f"d{i}.md": f"new06 t{i}" for i in range(10)}
    flag = {"on": False}
    _stop_when(monkeypatch, flag)
    orig_ensure = indices.ensure_index

    def ensure_then_flag(*a, **k):                              # Pass1 が終わり、新しい物理索引を作った直後に停止要求
        ok = orig_ensure(*a, **k)
        flag["on"] = True
        return ok

    monkeypatch.setattr(indices, "ensure_index", ensure_then_flag)
    with pytest.raises(background.StopRequested):
        build.index_world(world, content_sig="s2", row=offline_row(world))
    assert indices._alias_targets(world) == old and _physicals(world) == old   # 作りかけは消え、古い索引は無傷
    assert _hits(world, "old05") == ["o.md"] and indices._index_meta(world)["content_sig"] == "s1"


def test_low_space_keeps_the_old_index_and_reports_the_shortfall(env, monkeypatch):
    world, st = env
    st["texts"] = {"a.md": "gamma11 本文"}
    build.index_world(world, content_sig="s1", row=offline_row(world))
    old = indices._alias_targets(world)
    size = indices._store_bytes(old)
    assert size > 0 and indices._es_free_bytes() > 0
    monkeypatch.setattr(indices, "_es_free_bytes", lambda: 1)       # ES の空きが作り直しに要る量に満たない
    st["texts"] = {"c.md": "delta12 新しい"}
    r = build.index_world(world, content_sig="s2", row=offline_row(world))
    assert r["error"] == "insufficient_space" and r["indexed"] == 0
    need = es_publish.space_need(size)
    assert r["free_bytes"] == 1 and r["need_bytes"] == need and r["shortfall_bytes"] == need - 1
    assert indices._alias_targets(world) == old and _physicals(world) == old   # 古い索引はそのまま残り、作りかけも無い
    assert _hits(world, "gamma11") == ["a.md"] and _hits(world, "delta12") == []   # 検索は空にならない
    assert indices._index_meta(world)["content_sig"] == "s1" and freshness.needs_reindex(world, "s2")


def test_low_space_stop_in_a_run_keeps_the_old_index_and_the_next_update_rebuilds(env, monkeypatch):
    world, st = env
    st["texts"] = {"o.md": "old13"}
    build.index_world(world, content_sig="s1", row=offline_row(world))
    old = indices._alias_targets(world)
    orig_free, orig_in_run = indices._es_free_bytes, background.in_run
    monkeypatch.setattr(indices, "_es_free_bytes", lambda: 1)
    monkeypatch.setattr(background, "in_run", lambda: True)
    st["texts"] = {f"d{i}.md": f"new14 t{i}" for i in range(10)}
    with pytest.raises(background.LowDiskStop):
        build.index_world(world, content_sig="s2", row=offline_row(world))
    assert indices._alias_targets(world) == old and _physicals(world) == old
    assert _hits(world, "old13") == ["o.md"] and freshness.needs_reindex(world, "s2")
    monkeypatch.setattr(indices, "_es_free_bytes", orig_free)       # 空きが戻った次の更新
    monkeypatch.setattr(background, "in_run", orig_in_run)
    assert build.index_world(world, content_sig="s2", row=offline_row(world))["indexed"] == 10
    assert len(_hits(world, "new14")) == 10 and not freshness.needs_reindex(world, "s2")


def test_bulk_progress_log_shows_es_free_space_and_warns_once_when_low(env, monkeypatch, caplog):
    world, st = env
    st["texts"] = {f"d{i}.md": f"free15 t{i}" for i in range(10)}
    monkeypatch.setattr(checkpoints, "_LOW_FREE_WARN_BYTES", 1 << 62)    # 実の空きが必ず下回る
    with caplog.at_level("INFO"):
        assert build.index_world(world, content_sig="s1", row=offline_row(world))["indexed"] == 10
    progress = [m for m in caplog.messages if m.startswith("取り込みの進み具合: 全文索引に書き込んでいます ") and "件（" in m]
    assert progress and all("ES の空き" in m for m in progress)
    assert sum("5GB を切りました" in m for m in caplog.messages) == 1


def _compact_small(monkeypatch, settle=0, segments=True):
    monkeypatch.setattr(bulk, "_ES_COMPACT_MIN_CHUNKS", 1)
    monkeypatch.setattr(bulk, "_ES_COMPACT_SETTLE_SEC", settle)
    monkeypatch.setattr(bulk, "_ES_COMPACT_POLL_SEC", 0.05)
    if segments:                                                # まとまりごとに flush してセグメントを増やす（畳む相手を作る）
        orig = bulk._StreamingBulkSender.send_group

        def send(self, ids, bodies, vec_by_idx):
            ok = orig(self, ids, bodies, vec_by_idx)
            es_base._req("POST", f"/{self.idx}/_flush")
            return ok

        monkeypatch.setattr(bulk, "_ES_BULK_BATCH_MAX_DOCS", 1)
        monkeypatch.setattr(bulk._StreamingBulkSender, "send_group", send)


def test_compaction_at_the_end_keeps_every_chunk(env, monkeypatch, caplog):
    world, st = env
    st["texts"] = {f"d{i}.md": f"compact16 t{i}" for i in range(10)}
    _compact_small(monkeypatch)
    calls, merges = [], []
    orig, orig_req = bulk._compact_building, es_base._req
    monkeypatch.setattr(bulk, "_compact_building", lambda w, idx: (calls.append(idx), orig(w, idx)))

    def req(method, path, body=None, **kw):
        if "/_forcemerge" in path:
            merges.append(path)
        return orig_req(method, path, body, **kw)

    monkeypatch.setattr(es_base, "_req", req)
    with caplog.at_level("INFO"):
        r = build.index_world(world, content_sig="s1", row=offline_row(world))
    assert r["indexed"] == 10 and "error" not in r and r["vectors"] is True
    assert calls == indices._alias_targets(world) and len(merges) == 1  # 付け替える索引を、終わりに 1 回だけ畳む
    assert sum("検索の索引を詰めています を始めます" in m for m in caplog.messages) == 1
    assert len(_hits(world, "compact16")) == 10
    assert _count_where(world, {"exists": {"field": "embedding"}}) == 10
    assert not [x for x in caplog.records if x.levelname == "WARNING" and "詰め" in x.getMessage()]


@pytest.mark.parametrize("broken", ["forcemerge_error", "task_never_ends"])
def test_compaction_failure_or_timeout_warns_once_and_the_ingest_succeeds(env, monkeypatch, caplog, broken):
    world, st = env
    st["texts"] = {f"d{i}.md": f"compact17 t{i}" for i in range(4)}
    _compact_small(monkeypatch)
    monkeypatch.setattr(bulk, "_ES_COMPACT_TIMEOUT_SEC", 0.2)
    orig = es_base._req

    def req(method, path, body=None, **kw):
        if broken == "forcemerge_error" and "/_forcemerge" in path:
            raise OSError("boom")
        if broken == "task_never_ends" and path.startswith("/_tasks/"):
            return {"completed": False}
        return orig(method, path, body, **kw)

    monkeypatch.setattr(es_base, "_req", req)
    with caplog.at_level("WARNING", logger="sherpa"):
        r = build.index_world(world, content_sig="s1", row=offline_row(world))
    assert r["indexed"] == 4 and "error" not in r
    assert len(_hits(world, "compact17")) == 4 and indices._index_meta(world)["content_sig"] == "s1"
    assert len([x for x in caplog.records if x.levelname == "WARNING" and "詰め" in x.getMessage()]) == 1


def test_stop_while_waiting_to_compact_discards_the_building_index(env, monkeypatch):
    world, st = env
    st["texts"] = {"o.md": "old18"}
    build.index_world(world, content_sig="s1", row=offline_row(world))
    old = indices._alias_targets(world)
    st["texts"] = {f"d{i}.md": f"new18 t{i}" for i in range(10)}
    _compact_small(monkeypatch, settle=30, segments=False)
    flag = {"on": False}
    _stop_when(monkeypatch, flag)
    orig_req = es_base._req

    def req(method, path, body=None, **kw):
        out = orig_req(method, path, body, **kw)
        if path.endswith("/_flush"):
            flag["on"] = True                                   # 詰める前の待ちの間に停止要求
        return out

    monkeypatch.setattr(es_base, "_req", req)
    t0 = time.monotonic()
    with pytest.raises(background.StopRequested):
        build.index_world(world, content_sig="s2", row=offline_row(world))
    assert time.monotonic() - t0 < 10                           # 待ち（30 秒）の途中で止まる
    assert indices._alias_targets(world) == old and _physicals(world) == old
    assert _hits(world, "old18") == ["o.md"] and indices._index_meta(world)["content_sig"] == "s1"


def test_resume_after_stop_does_not_ask_the_destination_for_cached_vectors(env, monkeypatch):
    world, st = env
    st["texts"] = {f"d{i}.md": f"resume07 t{i}" for i in range(10)}
    flag = {"on": False}
    _stop_when(monkeypatch, flag)
    base = embeddings.embed

    def embed_then_stop(texts, ec, **kw):
        out = base(texts, ec, **kw)
        flag["on"] = len(st["embed_calls"]) >= 2
        return out

    monkeypatch.setattr(embeddings, "embed", embed_then_stop)
    with pytest.raises(background.StopRequested):
        build.index_world(world, content_sig="s1", row=offline_row(world))
    sent_first = [t for call in st["embed_calls"] for t in call if t not in embed_keep.REF_TEXTS]   # 宛先の確かめの決まった文は除く
    assert 0 < len(sent_first) < 10
    flag["on"] = False
    monkeypatch.setattr(embeddings, "embed", base)
    st["embed_calls"].clear()
    r = build.index_world(world, content_sig="s1", row=offline_row(world))
    sent_second = [t for call in st["embed_calls"] for t in call]
    assert not set(sent_first) & set(sent_second)                # キャッシュ済みの分は問い合わせない
    assert len(sent_first) + len(sent_second) == 10
    assert r["reused"] == len(sent_first) and r["vectors"] is True


def test_failed_group_is_indexed_without_vector_and_found_by_fulltext(env):
    world, st = env
    st["texts"] = {f"d{i}.md": f"partial08 uniq{i}x" for i in range(10)}
    st["embed_fail_calls"] = {2}                                # 2 つ目のまとまり（3 件）だけ失敗
    r = build.index_world(world, content_sig="s1", row=offline_row(world))
    assert r.get("error") is None and r["vectors_missing"] == 3 and "embed_degraded" not in r
    assert _count_where(world, {"match_all": {}}) == 10
    assert _count_where(world, {"term": {"vector_status": "missing"}}) == 3
    assert _count_where(world, {"exists": {"field": "embedding"}}) == 7
    assert _count_where(world, {"bool": {"must": [{"exists": {"field": "embedding"}}],
                                         "must_not": [{"term": {"vector_status": "missing"}}]}}) == 7
    missing_docs = es_base._req("POST", f"/{es_base._index(world)}/_search",
                           {"size": 10, "query": {"term": {"vector_status": "missing"}}})["hits"]["hits"]
    for h in missing_docs:
        assert h["_source"]["doc_id"] in _hits(world, h["_source"]["text"].split()[-1])   # 全文検索で見つかる
    assert freshness.needs_reindex(world, "s1") is False                # missing は全再構築の理由にしない


def test_fill_missing_vectors_fills_once_without_duplicates(env):
    world, st = env
    st["texts"] = {f"d{i}.md": f"fill09 uniq{i}x" for i in range(10)}
    st["embed_fail_calls"] = {2}
    build.index_world(world, content_sig="s1", row=offline_row(world))
    texts_before = _texts(world)
    st["embed_fail_calls"] = set()
    st["embed_calls"].clear()
    embed_fill._embed_failed_at.clear()
    r = missing_vectors.fill_missing_vectors(world, ingest_no=1)
    assert r == {"available": True, "filled": 3, "missing": 0}
    assert _count_where(world, {"match_all": {}}) == 10          # 二重に入らない
    assert _count_where(world, {"exists": {"field": "embedding"}}) == 10
    assert _count_where(world, {"term": {"vector_status": "missing"}}) == 0
    texts_after = _texts(world)
    assert texts_after == texts_before                           # 本文は触らない
    st["embed_calls"].clear()
    assert missing_vectors.fill_missing_vectors(world, ingest_no=1) == {"available": True, "filled": 0, "missing": 0}   # 2 回目は何もしない
    assert st["embed_calls"] == []
    assert _count_where(world, {"match_all": {}}) == 10


def test_fill_missing_vectors_leaves_unobtained_and_respects_cooldown_and_stop(env, monkeypatch):
    world, st = env
    st["texts"] = {f"d{i}.md": f"keep10 uniq{i}x" for i in range(4)}
    st["embed_all_fail"] = True
    r = build.index_world(world, content_sig="s1", row=offline_row(world))
    assert r["vectors_missing"] == 4 and r["embed_degraded"] is True
    st["embed_calls"].clear()
    assert missing_vectors.fill_missing_vectors(world, ingest_no=1)["skipped"] == "embed_recently_failed"   # 失敗の直後は叩き直さない
    assert st["embed_calls"] == []
    embed_fill._embed_failed_at.clear()
    assert missing_vectors.fill_missing_vectors(world, ingest_no=1) == {"available": True, "filled": 0, "missing": 4}   # 取れなければ missing のまま
    st["embed_all_fail"] = False
    embed_fill._embed_failed_at.clear()
    flag = {"on": True}
    _stop_when(monkeypatch, flag)
    with pytest.raises(background.StopRequested):
        missing_vectors.fill_missing_vectors(world, ingest_no=1)
    assert _count_where(world, {"term": {"vector_status": "missing"}}) == 4
    flag["on"] = False
    assert missing_vectors.fill_missing_vectors(world, ingest_no=1)["missing"] == 0


def test_migration_from_a_real_index_named_like_the_alias(env):
    world, st = env
    alias = es_base._index(world)
    es_base._req("PUT", "/" + alias, indices._mapping(3, "standard", {"content_sig": "s1", "mapping_version": "10", "doc_count": 1}))
    es_base._req("PUT", f"/{alias}/_doc/x?refresh=true", {"doc_id": "legacy.md", "text": "legacy11 本文", "ext": ".md"})
    es_base._req("PUT", f"/{alias}-g1", {})                           # 前回落ちた作りかけ
    assert indices._index_kind(world) == "index" and freshness.needs_reindex(world, "s1") is True
    assert _hits(world, "legacy11") == ["legacy.md"]             # 作り直しが終わるまで旧索引で検索できる
    st["texts"] = {"n.md": "migrated12 本文"}
    r = build.index_world(world, content_sig="s1", row=offline_row(world))
    assert r["indexed"] == 1
    assert indices._index_kind(world) == "alias"
    assert indices._concrete_indices(world) == indices._alias_targets(world)   # 旧索引と作りかけは消え、物理索引だけが残る
    assert _hits(world, "migrated12") == ["n.md"] and _hits(world, "legacy11") == []
    assert freshness.needs_reindex(world, "s1") is False                # 移行は 1 回きり


def test_delete_world_removes_alias_and_every_physical_index(env):
    world, st = env
    st["texts"] = {"a.md": "del13 本文"}
    build.index_world(world, content_sig="s1", row=offline_row(world))
    es_base._req("PUT", f"/{es_base._index(world)}-g2", {})
    assert es_publish.delete_world(world, row=offline_row(world)) is True
    assert indices._concrete_indices(world) == [] and indices._alias_targets(world) == []
    assert indices.count(world) is None


def test_delete_orphan_removes_the_alias_and_every_physical_index_of_the_orphan(env):
    """孤児の索引はエイリアス名ごと、世代付きの物理索引も全部消える。別の索引は消さない。"""
    world, st = env
    st["texts"] = {"a.md": "orph21 本文"}
    build.index_world(world, content_sig="s1", row=offline_row(world))
    es_base._req("PUT", f"/{es_base._index(world)}-g2", {})
    other = "alias-rebuild-other-" + world[-6:]
    es_base._req("PUT", "/" + es_base._index(other), {})
    try:
        assert es_base._index(world) in indices.orphan_indices([])
        es_publish.delete_orphan(es_base._index(world), row=offline_row(es_base._index(world), kind="cleanup"))
        assert indices._concrete_indices(world) == []
        assert indices._concrete_indices(other) == [es_base._index(other)]
    finally:
        es_base._req("DELETE", "/" + es_base._index(other))


def test_orphan_indices_keep_generation_indices_of_a_registered_world(monkeypatch):
    """世代付きの物理索引は、エイリアス名（登録 world の索引名）で所有者を判定して残す。ほかの索引は孤児としてエイリアス名で返し、一覧では消さない。"""
    alias = es_base._index("registered")
    stray = "sherpa-kb-orphan-0123456789-g5"
    monkeypatch.setattr(indices, "list_kb_indices", lambda: [alias + "-g1700000000000", alias, stray])
    sent = []
    monkeypatch.setattr(es_base, "_req", lambda method, path, body=None, **kw: sent.append((method, path)) or {})
    assert indices.orphan_indices(["registered"]) == ["sherpa-kb-orphan-0123456789"]
    assert sent == []


def test_lost_cache_is_compared_with_the_vectors_in_the_index(env, monkeypatch):
    """キャッシュが消えていても、公開中の索引のベクトルとの余弦（本物の ES の点数から戻した値）で同じモデルかを見分ける。"""
    world, st = env
    st["texts"] = {f"d{i}.md": "compare0" + str(i) * (i + 1) for i in range(4)}
    build.index_world(world, content_sig="s1", row=offline_row(world))
    hits = es_base._req("POST", f"/{es_base._index(world)}/_search", {"size": 10, "_source": ["text"]})["hits"]["hits"]
    other = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [-1.0, 0.2, 0.4], [3.0, 0.9, 0.1]]
    for h in hits:
        q_doc = embeddings.quantize_vector(embeddings.to_vector(_vec(h["_source"]["text"])))
        for v in [_vec(h["_source"]["text"]), *other]:
            q = embeddings.quantize_vector(embeddings.to_vector(v))
            assert embed_keep._index_cosine(world, h["_id"], q) == pytest.approx(embed_keep._cosine(q, q_doc), abs=1e-3)

    path = embed_cache._embed_cache_db_path(world)
    path.unlink()
    assert build.index_world(world, content_sig="s2", row=offline_row(world)).get("error") is None   # 同じモデル
    pub = indices._alias_targets(world)
    path.unlink()
    monkeypatch.setattr(embeddings, "embed", lambda texts, ec, **kw: [[-x for x in _vec(t)] for t in texts])
    assert build.index_world(world, content_sig="s3", row=offline_row(world))["error"] == "embed_model_mismatch"
    assert indices._alias_targets(world) == pub
