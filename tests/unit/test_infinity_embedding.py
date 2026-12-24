"""Infinity の埋め込みを次回の検索データ作成・公開・切り戻しへつなぐ試験。
設定の解決・送信の確認・SQLite のキャッシュ・索引作成は本物を流す。偽物は設定の保存先・HTTP を開く所・ES だけ。
"""
from __future__ import annotations

import copy
import io
import json
import threading
import urllib.error
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from test_embed_keep import _ES, _sent, _vec

from sherpa import (corpus_docs, doc_text, embed_config, embedding_choice, embeddings, es_publish, llm, metering, scope_sel, store,
                    worlds)
from sherpa.es import base, build, embed_cache, embed_fill, embed_keep, freshness, indices, search
from sherpa.parts.read.kb_tools import hit_search
from sherpa.publication import binding, cache, models, runtime
from sherpa.publication import state as publication_state
from tests._replace_row import offline_row

W = "w"
URL, OTHER = "https://gpu.internal:7997", "https://gpu.internal:7998"
OLD, NEW = "demo/old", "demo/new"
KEY, KEY_OTHER, KEY_NEXT = "example-key-a", "example-key-b", "example-key-next"


def _registry(name):
    return {"name": name, "kind": "infinity", "models": [{"name": m, "embed": True, "rerank": False} for m in (OLD, NEW)]}


def _slot(name, model, url=URL, dim=4):
    return {"slot": name, "id": name, "status": "ready", "settings": {
        "provider": "infinity", "model": model, "dimensions": dim, "url": url, "target": models._target({}, url)}}


@pytest.fixture
def env(monkeypatch, tmp_path):
    system = {"ollama_url": "http://localhost:11434", "embed_provider": "ollama",
              "ollama_allowlist": ["gpu.internal:7997", "gpu.internal:7998"],
              "ai_registry": {URL: _registry("検索用A"), OTHER: _registry("検索用B")},
              "infinity_keys": {URL: {"key": KEY, "mark": "a"}, OTHER: {"key": KEY_OTHER, "mark": "b"}}}
    r = SimpleNamespace(system=system, unreadable=False, sent=[], sizes=[], swap_on=None, ok_texts=[], replies=[], down=False, dim=4,
                        flavor={OLD: 0, NEW: 1}, usage=[], slots={"live": _slot("A", OLD), "standby": _slot("B", NEW)},
                        es={"A": _ES(), "B": _ES()})
    texts = {f"d{i}.md": f"本文{i}" for i in range(6)}

    def read(**kw):
        if r.unreadable:
            raise RuntimeError("down")
        return copy.deepcopy(system)

    def send(request, timeout=None):
        body = json.loads(request.data)
        r.sent.append((request.full_url, request.get_header("Authorization"), body["model"]))
        r.sizes.append(len(body["input"]))
        failure = 503 if r.down else r.replies.pop(0) if r.replies else None
        if isinstance(failure, int):
            raise urllib.error.HTTPError(request.full_url, failure, "", {}, io.BytesIO(b"secret body"))
        if failure:
            raise failure
        if r.swap_on in body["input"]:
            r.flavor[NEW] = 0   # この文が届いた時から、同じ名前で別のモデルが答える
        r.ok_texts.extend(body["input"])
        rows = [{"index": i, "embedding": _vec(t, r.dim, r.flavor[body["model"]])} for i, t in enumerate(body["input"])]
        return io.BytesIO(json.dumps({"model": body["model"], "data": rows}).encode())

    def es():
        return r.es[binding.current()["slot"]]

    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    monkeypatch.setenv("SHERPA_MCP_PATH_RULES", "{}")
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path))
    for name in ("get_system_settings", "_read_system_settings_fresh"):
        monkeypatch.setattr(store, name, read)
    monkeypatch.setattr(publication_state, "read", lambda world: r.slots)
    monkeypatch.setattr(llm, "urlopen_no_redirect", send)
    monkeypatch.setattr(embeddings, "_sleep", lambda s: None)
    monkeypatch.setattr(metering, "record", lambda *a, **k: r.usage.append((a, k)))
    monkeypatch.setattr(embed_fill, "_EMBED_FLUSH_CHUNKS", 2)
    monkeypatch.setattr(worlds, "world_dir", lambda w, *a, **k: None)
    monkeypatch.setattr(corpus_docs, "world_documents",
                        lambda w, **kw: [{"name": n, "rel": n, "ext": ".md", "branch": "office"} for n in sorted(texts)])
    monkeypatch.setattr(doc_text, "read_world_doc_text", lambda w, d: texts[d["name"]])
    monkeypatch.setattr(base, "available", lambda: True)
    monkeypatch.setattr(base, "_http", lambda method, path, body, ndjson, timeout: es().req(method, path, body))
    monkeypatch.setattr(indices, "_alias_targets", lambda w: [es().pub_name] if es().pub_name else [])
    monkeypatch.setattr(indices, "ensure_index", lambda *a, **k: es().ensure_index(*a, **k))
    monkeypatch.setattr(build, "_activate_index", lambda *a, **k: es().activate(*a, **k))
    monkeypatch.setattr(build, "_drop_stale_physicals", lambda w, **k: True)
    monkeypatch.setattr(build, "_rebuild_space_shortfall", lambda w: None)
    monkeypatch.setattr(build, "_discard_building", lambda w: indices._building.pop(w, None))
    monkeypatch.setattr(build, "_write_marks", lambda *a, **k: None)
    monkeypatch.setattr(freshness, "_confirm_content_sig",
                        lambda w, sig, idx=None, **kw: es().metas[idx].__setitem__("content_sig", sig))
    monkeypatch.setattr(search, "_search_req", lambda world, body: {"hits": {"hits": [
        {"_id": "1", "_source": {"doc_id": "a.md", "line": 1, "text": "質問"}, "_score": 1.0}]}})
    embed_fill._embed_failed_at.clear()
    return r


def _build(slot):
    with binding.select(W, slot):
        return build.index_world(W, content_sig="sig", row=offline_row(W))


def _ec(slot):
    with binding.select(W, slot):
        return embed_config.cfg(probe=False)


def _ask(slot, **args):
    with binding.select(W, slot):
        return hit_search._es_raw_hits(args, W, scope_sel.ALL, None, "質問", 5)


# ===== 次回の設定 =====

def test_assignment_affects_only_the_next_build(env, monkeypatch):
    env.system["ai_assignments"] = {"embed": {"connection": URL, "model": NEW}}
    monkeypatch.setattr(indices, "_index_meta", lambda w: {})
    chosen = models.settings(W)
    assert {k: chosen[k] for k in ("provider", "model", "dimensions", "url")} == {
        "provider": "infinity", "model": NEW, "dimensions": None, "url": URL}
    assert "key" not in json.dumps(chosen)
    assert models.existing(W)["provider"] == "ollama" and embed_config.cfg(probe=False)["provider"] == "ollama"
    assert not models.changed({**chosen, "dimensions": 4}, models.settings(W))
    env.system["ai_assignments"]["embed"]["model"] = OLD
    assert models.changed({**chosen, "dimensions": 4}, models.settings(W))
    monkeypatch.setenv("SHERPA_DISABLE_EMBED", "1")
    assert models.settings(W)["provider"] is None
    assert env.sent == []


def test_dimension_is_measured_only_when_probing(env):
    slot = _slot("B", NEW, dim=None)
    assert _ec(slot)["dim"] is None and env.sent == []
    with binding.select(W, slot):
        assert embed_config.cfg()["dim"] == 4
        env.down = True
        assert embed_config.cfg()["dim"] is None


# ===== 送信の直前の確認 =====

@pytest.mark.parametrize("block", ["registration", "use", "allowlist", "disabled", "unreadable"])
def test_nothing_is_sent_unless_registration_can_be_confirmed(env, monkeypatch, block):
    ec, before = _ec(env.slots["standby"]), copy.deepcopy(env.system)
    if block == "registration":
        del env.system["ai_registry"][URL]
    elif block == "use":
        env.system["ai_registry"][URL]["models"][1]["embed"] = False
    elif block == "allowlist":
        env.system["ollama_allowlist"] = []
    elif block == "disabled":
        monkeypatch.setenv("SHERPA_DISABLE_EMBED", "1")
    else:
        env.unreadable = True
    assert embeddings.embed(["架空の文"], ec) is None
    assert env.sent == [] and env.usage == []
    env.system.update(before)
    env.unreadable = False
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    assert embeddings.embed(["架空の文"], ec)


def test_current_key_of_the_destination_is_read_at_send_time(env):
    ec = _ec(env.slots["standby"])
    assert "key" not in ec
    embeddings.embed(["架空の文"], ec)
    env.system["infinity_keys"][URL] = {"key": KEY_NEXT, "mark": "next"}
    embeddings.embed(["架空の文"], ec)
    assert env.sent == [(URL + "/embeddings", f"Bearer {key}", NEW) for key in (KEY, KEY_NEXT)]
    (args, kw) = env.usage[0]
    assert args == ("embed", "infinity", NEW, None) and kw["calls"] == 1   # 使用量は 0 でなく不明


@pytest.mark.parametrize("reply, kind, calls", [
    (503, None, 2), (401, "http", 1), (302, "http", 1), (ConnectionResetError(), None, 2), (TimeoutError(), None, 2)])
def test_only_temporary_failures_are_retried(env, caplog, reply, kind, calls):
    env.replies = [reply]
    vectors, failure = embeddings.embed_with_failure(["架空の文"], _ec(env.slots["standby"]))
    assert (failure and failure.kind) == kind and bool(vectors) == (kind is None)
    assert len(env.sent) == calls
    assert KEY not in caplog.text and "secret body" not in caplog.text and "架空の文" not in caplog.text


def test_wrong_dimension_is_rejected_without_retry(env):
    env.dim = 3
    vectors, failure = embeddings.embed_with_failure(["架空の文"], _ec(env.slots["standby"]))
    assert vectors is None and failure.kind == "dimension" and len(env.sent) == 1


# ===== 作成・公開・切り戻し =====

def test_same_dimension_model_is_embedded_again_and_both_sides_answer_with_their_own_model(env):
    a, b = env.slots["live"], env.slots["standby"]
    assert _build(a).get("error") is None
    before = copy.deepcopy(env.es["A"].published)
    env.ok_texts.clear()
    assert _build(b).get("error") is None
    assert sorted(_sent(env)) == [f"本文{i}" for i in range(6)]   # A のベクトルを使い回さない
    assert {k: env.es["B"].published[k] for k in ("embed_provider", "embed_model", "embed_url", "dim")} == {
        "embed_provider": "infinity", "embed_model": NEW, "embed_url": URL, "dim": 4}
    assert env.es["A"].published == before
    assert env.es["A"].published_bodies()[0]["embedding"] != env.es["B"].published_bodies()[0]["embedding"]
    for slot, model in ((a, OLD), (b, NEW), (a, OLD)):   # 公開前・公開後・切り戻し後
        env.sent.clear()
        hits, reason, mode = _ask(slot)
        assert hits and reason is None and mode == "hybrid" and [s[2] for s in env.sent] == [model]
    env.ok_texts.clear()
    assert _build(b).get("error") is None and _sent(env) == []   # 同じモデルと確かめたキャッシュは再利用する


def test_failed_build_keeps_the_live_index_and_can_be_retried(env):
    a, b = env.slots["live"], env.slots["standby"]
    _build(a)
    before = copy.deepcopy(env.es["A"].published)
    env.down = True
    assert _build(b)["error"] == "embedding_incomplete"
    assert env.es["B"].created == [] and env.es["A"].published == before
    env.down = False
    assert _ask(a)[1] is None
    assert _build(b).get("error") is None and env.es["B"].published["embed_model"] == NEW


def test_cache_is_not_used_when_the_model_cannot_be_confirmed(env):
    b = env.slots["standby"]
    _build(b)
    env.es["B"], env.down = _ES(), True   # 索引は無く、キャッシュだけが残っている
    assert _build(b)["error"] == "embedding_incomplete" and env.es["B"].created == []


def test_replaced_model_under_the_same_name_is_not_mixed(env):
    b = env.slots["standby"]
    _build(b)
    before = copy.deepcopy(env.es["B"].published)
    env.flavor[NEW] = 0
    assert _build(b)["error"] == "embed_model_mismatch" and env.es["B"].published == before


def _cached(slot):
    with binding.select(W, slot):
        ec = embed_config.cfg(probe=False)
        keys = {embed_cache._chunk_key(ec, f"本文{i}"): f"本文{i}" for i in range(6)}
        found = embed_cache._lookup_local(W, list(keys), 4, in_use=False)
    return {keys[k]: v for k, v in found.items()}


@pytest.mark.parametrize("parallel", [1, 4])
@pytest.mark.parametrize("limit", [1, 2, 3, 4, 50])
def test_model_replaced_during_the_build_is_stopped_before_its_vectors_are_cached(env, monkeypatch, limit, parallel):
    b = env.slots["standby"]
    env.system.update(embed_batch_size=limit, embed_parallel=parallel)
    env.swap_on = "本文3"   # 2 つ目のまとまり（本文2・本文3）の途中
    first_saved = threading.Event()
    write, send = embed_cache._embed_cache_write_batch, llm.urlopen_no_redirect

    def record(*args, **kw):
        write(*args, **kw)
        first_saved.set()

    def swap_after_first(request, timeout=None):   # 先に送った要求でも、最初のまとまりを書いた後に替わる順に固定する
        if "本文3" in json.loads(request.data)["input"]:
            assert first_saved.wait(3)
        return send(request, timeout)

    monkeypatch.setattr(embed_cache, "_embed_cache_write_batch", record)
    monkeypatch.setattr(llm, "urlopen_no_redirect", swap_after_first)
    assert _build(b)["error"] == "embed_model_mismatch"
    assert env.es["B"].created == [] and env.es["B"].published is None
    assert max(env.sizes) <= limit
    assert _cached(b) == {t: embeddings.quantize_vector(_vec(t, 4, 1)) for t in ("本文0", "本文1")}
    env.swap_on, env.flavor[NEW] = None, 1
    env.ok_texts.clear()
    assert _build(b).get("error") is None and max(env.sizes) <= limit
    assert sorted(_sent(env)) == [f"本文{i}" for i in range(2, 6)]


def test_model_replaced_while_a_timed_out_request_is_split_is_not_cached(env):
    b = env.slots["standby"]
    env.system["embed_parallel"] = 1   # 時間切れになる要求を、最初の本文の送信に固定する
    env.replies = [None, TimeoutError()]  # 決まった文だけの最初の送信は通り、本文 2 件の送信が時間切れになる
    env.swap_on = "本文1"
    assert _build(b)["error"] == "embed_model_mismatch"
    assert _sent(env) == ["本文0", "本文1"] and _cached(b) == {}


def test_same_model_name_on_another_connection_is_embedded_again(env):
    _build(env.slots["standby"])
    moved = _slot("B", NEW, url=OTHER)
    meta = env.es["B"].published
    assert es_publish.embed_feature_matches(_ec(env.slots["standby"]), meta)
    assert not es_publish.embed_feature_matches(_ec(moved), meta)
    env.ok_texts.clear()
    env.sent.clear()
    assert _build(moved).get("error") is None
    assert len(_sent(env)) == 6 and {s[:2] for s in env.sent} == {(OTHER + "/embeddings", f"Bearer {KEY_OTHER}")}
    assert env.es["B"].published["embed_url"] == OTHER


# ===== 同じ名前のまま中身が替わったモデル =====

def _assert_vector_search_is_refused(env, slot, sent):
    env.sent.clear()
    hits, reason, mode = _ask(slot)
    assert hits and (reason, mode) == ("vector_feature_mismatch", "keyword")
    assert len(env.sent) == sent
    for explicit in ("vector", "hybrid"):
        assert _ask(slot, mode=explicit) == ([], "vector_feature_mismatch", explicit)


def test_replaced_model_is_not_searched_with_the_old_index(env):
    b = env.slots["standby"]
    env.system["embed_batch_size"] = 1   # 件数の設定が小さくても、質問と決まった文は分けない
    _build(b)
    env.flavor[NEW] = 0
    _assert_vector_search_is_refused(env, b, sent=1)
    env.flavor[NEW] = 1
    env.sent.clear()
    assert _ask(b)[1:] == (None, "hybrid") and len(env.sent) == 1
    assert _ask(b, mode="vector")[1] is None


def test_question_and_reference_texts_stay_in_one_request_after_a_timeout(env):
    b = env.slots["standby"]
    _build(b)
    env.sizes.clear()
    env.replies = [TimeoutError()]
    assert _ask(b)[1:] == (None, "hybrid")
    assert env.sizes == [1 + len(embed_keep.REF_TEXTS)] * 2   # 分けずに同じ要求を送り直す


# ===== 埋め込みを後回しにした全体の作り直し =====

def _defer_without_cache(env, slot):
    with binding.select(W, slot):
        embed_cache._delete_embed_cache(W)
    env.sent.clear()
    with embedding_choice.selected("defer"):
        result = _build(slot)
    assert env.sent == []
    return result


def test_deferred_rebuild_without_cache_keeps_the_refs_and_can_be_filled(env):
    b = env.slots["standby"]
    _build(b)
    refs = env.es["B"].published["embed_refs"]
    result = _defer_without_cache(env, b)
    assert result.get("error") is None and result["vectors_missing"] == 6
    meta = env.es["B"].published
    assert meta["embed_refs"] == refs and es_publish.embed_feature_matches(_ec(b), meta)
    env.flavor[NEW] = 0   # 後回しの間に中身が替わったモデルでは補充しない
    with binding.select(W, b), pytest.raises(embed_keep.EmbedModelMismatch):
        embed_fill._embed_fill(W, ["本文0"], _ec(b))
    env.flavor[NEW] = 1
    with binding.select(W, b):
        assert embed_fill._embed_fill(W, ["本文0"], _ec(b)) == ([embeddings.quantize_vector(_vec("本文0", 4, 1))], 0, 1)
    assert _ask(b)[1:] == (None, "hybrid")


@pytest.mark.parametrize("change", [{"embed_refs": None}, {"embed_refs": "broken"}, {"embed_model": OLD}, {"embed_url": OTHER}])
def test_deferred_rebuild_is_refused_before_the_swap_when_the_model_is_unconfirmed(env, change):
    b = env.slots["standby"]
    _build(b)
    env.es["B"].published.update(change)
    before, created = copy.deepcopy(env.es["B"].published), list(env.es["B"].created)
    assert _defer_without_cache(env, b)["error"] == "embed_model_unconfirmed"
    assert env.es["B"].published == before and env.es["B"].created == created
    env.es["B"].mapping_down = True
    assert _defer_without_cache(env, b)["error"] == "embed_model_unconfirmed" and env.es["B"].created == created


@pytest.mark.parametrize("refs, sent", [(None, 0), ("broken", 1)])
def test_index_whose_model_cannot_be_compared_is_not_searched_by_vector(env, refs, sent):
    b = env.slots["standby"]
    _build(b)
    env.es["B"].published["embed_refs"] = refs
    _assert_vector_search_is_refused(env, b, sent)


def test_switch_is_refused_unless_the_model_matches_the_index(env):
    b = env.slots["standby"]
    _build(b)
    runtime.verify_target(W, b, "admin")
    env.flavor[NEW] = 0
    with pytest.raises(HTTPException) as refused:
        runtime.verify_target(W, b, "admin")
    assert refused.value.status_code == 409
    runtime.verify_target(W, b, "admin", False)   # 作り直しの前は、前の索引と違っていても止めない
    env.flavor[NEW] = 1
    env.es["B"].published.pop("embed_refs")
    with pytest.raises(HTTPException):
        runtime.verify_target(W, b, "admin")


@pytest.mark.parametrize("replaced", [False, True])
def test_vectors_are_copied_between_sides_only_when_the_model_is_proven_same(env, replaced):
    a = env.slots["live"] = _slot("A", NEW)
    b = env.slots["standby"]
    _build(a)
    env.flavor[NEW] = 0 if replaced else 1
    env.ok_texts.clear()
    assert _build(b).get("error") is None
    assert len(_sent(env)) == (6 if replaced else 2)   # 最初のまとまりだけは、比べる控えを作るために送る
    bodies = env.es["B"].published_bodies()
    assert len(bodies) == 6
    for body in bodies:
        assert body["embedding"] == embeddings.vector_to_es_bytes(_vec(body["text"], 4, env.flavor[NEW]))
    assert (cache.shared_bytes(W, env.slots) == 0) == replaced


# ===== 使えないモデルでの検索 =====

@pytest.mark.parametrize("unregister, reason", [(True, "embedding_cloud_unavailable"), (False, "query_embed_failed")])
def test_unusable_model_falls_back_only_for_automatic_search(env, unregister, reason):
    a = env.slots["live"]
    _build(a)
    registry = env.system["ai_registry"].pop(URL) if unregister else env.system["ai_registry"][URL]
    env.down = True
    env.sent.clear()
    hits, got, mode = _ask(a)
    assert hits and got == reason and mode == "keyword"
    for explicit in ("vector", "hybrid"):
        assert _ask(a, mode=explicit) == ([], reason, explicit)
    assert unregister == (env.sent == [])
    env.system["ai_registry"][URL], env.down = registry, False
    assert _ask(a, mode="vector")[1] is None


def test_previous_ollama_destination_without_permission_is_unusable_not_an_error(env):
    url = "http://old.internal:11434"
    record = {"slot": "A", "id": "A", "settings": {
        "provider": "ollama", "model": "sample", "dimensions": 4, "url": url, "target": models._target({}, url)}}
    assert models.configured(record, env.system, None, probe=False, index_dim=4) is None
    env.system["ollama_allowlist"].append("old.internal:11434")
    assert models.configured(record, env.system, None, probe=False, index_dim=4)["url"] == url
