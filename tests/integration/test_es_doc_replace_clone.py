"""1 文書の入れ直し（索引の複製の中で入れ替えてから別名を切り替える）の実 ES・実 DB 検証。

ES・DB が無ければ SKIP。小さな資料フォルダ（3 文書・うち 1 件を入れ直す）を `index_world` で作ってから、派生を書き換えて `replace_document` を呼ぶ。
どの場面でも「別名から見えるその文書の断片が、古い組か新しい組のどちらかに丸ごと一致する」「ほかの文書の断片は変わらない」を確かめる。
文書の読み手と埋め込みの送り先は差し替える（外部境界）。名前は架空。
"""
from __future__ import annotations

import threading
import urllib.error
from pathlib import Path

import pytest

from sherpa import corpus_docs, doc_text, worlds, embeddings; from sherpa.es import doc_chunks, embed_fill, base, indices, embed_cache, build, reading, search
from sherpa import es_publish
from sherpa.es import doc_replace
from sherpa.store import replace_rows
from tests._replace_row import offline_row, row_for
from sherpa import scope_sel

_EC = {"provider": "fake", "model": "m", "dim": 3}
_OLD = "\n".join(f"oldword 行{i}" for i in range(1, 5))
_NEW = "\n".join(f"newword 行{i}" for i in range(1, 8))
_SIG = "s1"


def _vec(text: str) -> list:
    return [float(len(text) % 7 + 1), 0.5, 0.25]


class _Spy:
    """実 ES への要求を記録し、条件に当たる要求だけ落とす（外部境界の障害の再現）。"""

    def __init__(self, real):
        self.real, self.log, self.fail_if = real, [], None

    def __call__(self, method, path, body=None, **kw):
        self.log.append((method, path))
        if self.fail_if and self.fail_if(method, path, body, len(self.log)):
            raise urllib.error.URLError("injected")
        return self.real(method, path, body, **kw)


@pytest.fixture
def env(monkeypatch, tmp_path):
    if not base.available():
        pytest.skip("ES 未起動")
    try:
        row = row_for("probe-doc-replace-clone")
    except Exception as e:
        pytest.skip(f"DB 未接続: {type(e).__name__}")
    from _world_registry import register_test_world
    world = f"doc-clone-{tmp_path.name[-8:]}".lower()
    register_test_world(world)
    texts = {"a.md": _OLD, "b.md": "beta 行1\nbeta 行2\nbeta 行3", "c.md": "gamma 行1\ngamma 行2"}
    names = lambda: [{"name": n, "md_path": None, "top_scope": "t", "branch": "office"} for n in texts]   # noqa: E731
    monkeypatch.setattr(corpus_docs, "world_documents", lambda w, **k: names())
    monkeypatch.setattr(corpus_docs, "iter_world_documents",
                        lambda w, **k: [d for d in names() if d["name"] in {r for _p, r in k["files"]}])
    monkeypatch.setattr(doc_text, "read_world_doc_text", lambda w, d: texts[d["name"]])
    monkeypatch.setattr(worlds, "semantic_dir", lambda w: tmp_path / "semantic")
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: _EC)
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)
    monkeypatch.setattr(embeddings, "embed", lambda ts, ec, **kw: [_vec(t) for t in ts])
    monkeypatch.setattr(doc_chunks, "_CHUNK_LINES", 1)
    monkeypatch.setattr(embed_fill, "_EMBED_FLUSH_CHUNKS", 3)
    embed_fill._embed_failed_at.clear()
    es_publish.delete_world(world, row=offline_row(world))
    assert build.index_world(world, content_sig=_SIG, row=offline_row(world))["indexed"] == 3
    spy = _Spy(base._req)
    monkeypatch.setattr(base, "_req", spy)
    yield world, texts, spy, tmp_path
    indices._building.pop(world, None)
    es_publish.delete_world(world, row=offline_row(world))
    from sherpa.store import db
    with db._connect() as c:
        c.execute("DELETE FROM ingest_replacements WHERE kb_id=%s AND world IN (%s, %s)",
                  (db._KB_ID, world, "probe-doc-replace-clone"))


def _docs(world: str, rel: str | None = None) -> dict:
    """別名から見える断片の `{ID: 本文}`（`rel` を渡すとその文書だけ）。"""
    query = {"term": {"doc_id": rel}} if rel else {"match_all": {}}
    res = base._req("POST", f"/{base._index(world)}/_search", {"size": 1000, "query": query, "_source": ["text"]})
    return {h["_id"]: h["_source"]["text"] for h in res["hits"]["hits"]}


def _ids(rel: str, body: str) -> dict:
    return {f"{rel}#{i}": ln for i, ln in enumerate(body.splitlines(), 1)}


def _replace(world, texts, tmp_path, *, rel="a.md", row=None):
    return doc_replace.replace_documents(world, [(rel, tmp_path / rel)], row=row or row_for(world), content_sig=_SIG)


def _physicals(world) -> list:
    return [n for n in indices._concrete_indices(world) if n != base._index(world)]


def _assert_old(world, texts, spy, old_index, others):
    assert _docs(world, "a.md") == _ids("a.md", _OLD)
    assert {k: v for k, v in _docs(world).items() if not k.startswith("a.md")} == others
    assert indices._alias_targets(world) == [old_index] and _physicals(world) == [old_index]
    assert not _write_blocked(old_index)
    assert not [p for m, p in spy.log if p.startswith(f"/{old_index}/_bulk")]


def _write_blocked(idx: str) -> bool:
    s = base._req("GET", f"/{idx}/_settings?flat_settings=true")[idx]["settings"]
    return s.get("index.blocks.write") == "true"


def _setup(env):
    world, texts, spy, tmp_path = env
    old_index = indices._alias_targets(world)[0]
    others = {k: v for k, v in _docs(world).items() if not k.startswith("a.md")}
    texts["a.md"] = _NEW
    return world, texts, spy, tmp_path, old_index, others


def test_success_swaps_a_clone_and_never_writes_to_the_live_index(env):
    world, texts, spy, tmp_path, old_index, others = _setup(env)
    row = row_for(world)
    r = _replace(world, texts, tmp_path, row=row)
    assert r["chunks"] == 7 and r["deleted"] == 0 and r["doc_count"] == 12 and "error" not in r
    assert _docs(world, "a.md") == _ids("a.md", _NEW)
    assert {k: v for k, v in _docs(world).items() if not k.startswith("a.md")} == others
    now = indices._alias_targets(world)
    assert len(now) == 1 and now != [old_index] and _physicals(world) == now        # 古い索引は消え、別名はちょうど 1 つ
    assert indices._index_meta(world)["doc_count"] == indices.count(world) == 12
    assert not _write_blocked(now[0])
    assert not [p for m, p in spy.log if p.startswith(f"/{old_index}/_bulk")]       # 公開中の索引へ bulk を送っていない
    assert replace_rows.read_row(row.id).old_things.get(es_publish.SENT_KEY) is None


@pytest.mark.parametrize("case", ["after_clone", "mid_send", "embedding", "verify"])
def test_failure_keeps_the_old_set_and_a_rerun_gives_the_new_set(env, monkeypatch, case):
    world, texts, spy, tmp_path, old_index, others = _setup(env)
    with monkeypatch.context() as m:
        if case == "after_clone":    # 複製の直後の数え（複製は B の名前）で失敗
            spy.fail_if = lambda me, p, b, n: me == "POST" and p.endswith("/_count") and old_index not in p
        elif case == "mid_send":
            spy.fail_if = lambda me, p, b, n: p.endswith("/_bulk") and sum(x[1].endswith("/_bulk") for x in spy.log) >= 2
        elif case == "embedding":
            calls = []
            m.setattr(embeddings, "embed", lambda ts, ec, **kw: calls.append(1) or (None if len(calls) >= 2 else [_vec(t) for t in ts]))
        else:
            real = doc_replace._count
            m.setattr(doc_replace, "_count", lambda idx, q: real(idx, q) + (1 if "exists" in str(q) else 0))
        r = _replace(world, texts, tmp_path)
    spy.fail_if = None
    assert r.get("error") and not r.get("chunks")
    _assert_old(world, texts, spy, old_index, others)
    again = _replace(world, texts, tmp_path)
    assert "error" not in again and _docs(world, "a.md") == _ids("a.md", _NEW)
    assert len(_physicals(world)) == 1 and indices._alias_targets(world) == _physicals(world)


@pytest.mark.parametrize("applied", [True, False])
def test_lost_swap_response_keeps_both_indices_and_a_rerun_settles(env, monkeypatch, applied):
    world, texts, spy, tmp_path, old_index, others = _setup(env)
    row = row_for(world)
    real = base._req
    sent: list = []

    def lose(method, path, body=None, **kw):
        if method == "POST" and path == "/_aliases":
            sent.append(1)
            if applied:
                real(method, path, body, **kw)
            raise TimeoutError("response lost")
        if sent and method == "GET" and path.startswith("/_alias/"):   # 効いたかの確かめも読めない
            raise TimeoutError("response lost")
        return real(method, path, body, **kw)

    with monkeypatch.context() as m:
        m.setattr(base, "_req", lose)
        m.setattr(es_publish, "_CONFIRM_WAIT_SEC", 0)
        r = _replace(world, texts, tmp_path, row=row)
    assert r == {"available": True, "error": "alias_swap_unknown"}
    assert len(indices._concrete_indices(world)) == 2                                  # 新旧どちらも消さない
    assert _docs(world, "a.md") == _ids("a.md", _NEW if applied else _OLD)         # 見えるのは丸ごとどちらか
    again = _replace(world, texts, tmp_path, row=row)                              # 同じ行で流し直す
    assert "error" not in again and _docs(world, "a.md") == _ids("a.md", _NEW)
    assert len(_physicals(world)) == 1 and indices._alias_targets(world) == _physicals(world)
    assert {k: v for k, v in _docs(world).items() if not k.startswith("a.md")} == others


def test_failed_removal_of_the_old_index_still_succeeds_and_the_next_cleanup_removes_it(env):
    world, texts, spy, tmp_path, old_index, others = _setup(env)
    row = row_for(world)
    spy.fail_if = lambda me, p, b, n: me == "DELETE" and p == f"/{old_index}"
    r = _replace(world, texts, tmp_path, row=row)
    spy.fail_if = None
    assert "error" not in r and _docs(world, "a.md") == _ids("a.md", _NEW)
    assert old_index in indices._concrete_indices(world)
    assert es_publish.drop_stale_physicals(world, row=row) is True
    assert indices._concrete_indices(world) == indices._alias_targets(world) and old_index not in indices._concrete_indices(world)


def test_leftover_clone_from_a_previous_run_is_removed_before_starting(env):
    world, texts, spy, tmp_path, old_index, others = _setup(env)
    leftover = base._index(world) + "-g1"
    base._req("PUT", "/" + leftover, {})
    assert "error" not in _replace(world, texts, tmp_path)
    assert leftover not in indices._concrete_indices(world) and len(indices._concrete_indices(world)) == 1


def test_empty_result_and_a_document_without_old_chunks(env):
    world, texts, spy, tmp_path, old_index, others = _setup(env)
    texts["a.md"] = ""                                                               # 断片が 0 件になる入れ直し
    r = _replace(world, texts, tmp_path)
    assert r["chunks"] == 0 and r["deleted"] == 4 and "error" not in r and _docs(world, "a.md") == {}
    assert {k: v for k, v in _docs(world).items() if not k.startswith("a.md")} == others
    texts["d.md"] = "delta 行1\ndelta 行2"                                           # 古い断片が無い文書
    r = _replace(world, texts, tmp_path, rel="d.md")
    assert r["chunks"] == 2 and r["deleted"] == 0 and _docs(world, "d.md") == _ids("d.md", texts["d.md"])


def test_searches_never_see_a_mix_while_the_document_is_replaced_repeatedly(env):
    world, texts, spy, tmp_path, old_index, others = _setup(env)
    state = {"stop": False, "mixed": 0, "failed": 0, "runs": 0, "seen": 0}

    def searcher():
        while not state["stop"]:
            def group():
                hits, reason = search.search(world, "oldword newword", k=50, vector=False, scope_paths=scope_sel.ALL)
                return hits, reason, search.chunk_ids_for_parent(world, "a.md", ["none"])

            hits, reason, _ids_ = reading.one_index(world, group)
            state["failed"] += reason is not None
            kinds = {("old" if "oldword" in h["text"] else "new") for h in hits if h.get("doc_id") == "a.md"}
            state["seen"] += bool(kinds)
            state["mixed"] += len(kinds) > 1

    t = threading.Thread(target=searcher, daemon=True)
    t.start()
    try:
        for i in range(6):
            texts["a.md"] = _NEW if i % 2 == 0 else _OLD
            assert "error" not in _replace(world, texts, tmp_path)
            state["runs"] += 1
    finally:
        state["stop"] = True
        t.join(timeout=10)
    assert state["runs"] == 6 and state["seen"] > 0 and state["mixed"] == 0 and state["failed"] == 0


def test_leftovers_of_a_previous_run_are_cleaned_before_any_other_check(env):
    """前の回の残り（公開中の索引の書き込み禁止・公開していない索引）は、署名の不一致で早く返る回でも片付く。"""
    world, texts, spy, tmp_path, old_index, others = _setup(env)
    leftover = base._index(world) + "-g1"
    base._req("PUT", "/" + leftover, {})
    assert es_publish.set_write_block(old_index, True)
    r = doc_replace.replace_documents(world, [("a.md", tmp_path / "a.md")], row=row_for(world), content_sig="another-sig")
    assert r == {"available": True, "error": "index_stale"}
    assert not _write_blocked(old_index) and indices._concrete_indices(world) == [old_index]


def test_write_block_is_lifted_even_when_the_leftover_cannot_be_deleted(env):
    """前の回の残りの索引を消せなかった回でも、公開中の索引の書き込み禁止は外す。"""
    world, texts, spy, tmp_path, old_index, others = _setup(env)
    leftover = base._index(world) + "-g1"
    base._req("PUT", "/" + leftover, {})
    assert es_publish.set_write_block(old_index, True)
    spy.fail_if = lambda method, path, body, n: method == "DELETE" and path == "/" + leftover
    r = _replace(world, texts, tmp_path)
    spy.fail_if = None
    assert r == {"available": True, "error": "delete_failed"}
    assert not _write_blocked(old_index) and _docs(world, "a.md") == _ids("a.md", _OLD)


def test_cache_keys_of_old_text_are_dropped_even_when_the_chunk_id_is_reused(env):
    """同じ ID で本文だけ変わった断片の古いキャッシュのキーも消す。ほかの文書が同じ本文を持つ分は残す。"""
    world, texts, spy, tmp_path, old_index, others = _setup(env)
    texts["a.md"] = _OLD
    texts["b.md"] = "beta 行1\noldword 行2\nbeta 行3"          # a.md の 2 行目と同じ本文
    assert build.index_world(world, content_sig=_SIG, row=offline_row(world))["indexed"] == 3
    texts["a.md"] = _NEW
    key = lambda t: embed_cache._chunk_key(_EC, t)                         # noqa: E731
    cached = lambda t: bool(embed_cache._embed_cache_lookup_batch(world, [key(t)], _EC["dim"]))   # noqa: E731
    assert cached("oldword 行1") and cached("oldword 行2")
    assert "error" not in _replace(world, texts, tmp_path)
    assert not cached("oldword 行1") and not cached("oldword 行3") and not cached("oldword 行4")
    assert cached("oldword 行2") and cached("newword 行1")
    # 走査（scroll）を開いてから閉じるまでの間に、断片ごとの問い合わせを挟まない（走査の期限を、問い合わせの数で使い切らない）
    inside = False
    for method, path in spy.log:
        if path.endswith("/_search?scroll=1m"):
            inside = True
        elif method == "DELETE" and path == "/_search/scroll":
            inside = False
        elif inside:
            assert path == "/_search/scroll", path


def test_cache_cleanup_is_skipped_when_too_many_chunks_changed(env, monkeypatch):
    """変わった断片が上限を超える入れ直しは、上限を 1 つ超えた所でキーを集めるのをやめ、キャッシュの掃除の確かめ（断片ごとの問い合わせ）を飛ばしてキーを残す。入れ直しは成功する。"""
    world, texts, spy, tmp_path, old_index, others = _setup(env)
    monkeypatch.setattr(doc_replace, "_KEY_CHECK_MAX", 2)
    monkeypatch.setattr(doc_replace, "_SCROLL_PAGE", 1)
    cached = lambda t: bool(embed_cache._embed_cache_lookup_batch(world, [embed_cache._chunk_key(_EC, t)], _EC["dim"]))   # noqa: E731
    assert cached("oldword 行1")
    del spy.log[:]
    assert "error" not in _replace(world, texts, tmp_path)
    assert not any(path.endswith("/_search") for _method, path in spy.log)
    opened = next(i for i, (_m, path) in enumerate(spy.log) if path == f"/{old_index}/_search?scroll=1m")
    closed = next(i for i, (m, path) in enumerate(spy.log) if i > opened and m == "DELETE" and path == "/_search/scroll")
    assert [path for _m, path in spy.log[opened + 1:closed]] == ["/_search/scroll"] * 2     # 3 件目の候補で打ち切る
    assert _docs(world, "a.md") == _ids("a.md", _NEW) and cached("oldword 行1") and cached("newword 行1")


def test_one_mismatched_document_discards_the_clone_of_a_multi_document_replace(env, monkeypatch):
    """複数の文書をまとめた入れ替えで 1 文書の確かめが合わなければ、複製を捨て、公開中の索引は全部の文書が古いままになる。流し直せば両方入る。"""
    world, texts, spy, tmp_path, old_index, others = _setup(env)
    old_b = _docs(world, "b.md")
    texts["b.md"] = "beta2 行1\nbeta2 行2"
    docs = [("a.md", tmp_path / "a.md"), ("b.md", tmp_path / "b.md")]
    real = doc_replace._count
    with monkeypatch.context() as m:
        m.setattr(doc_replace, "_count", lambda idx, q: real(idx, q) + (1 if "b.md" in str(q) and "exists" in str(q) else 0))
        r = doc_replace.replace_documents(world, docs, row=row_for(world), content_sig=_SIG)
    assert r == {"available": True, "error": "verify_failed"}
    assert _docs(world, "a.md") == _ids("a.md", _OLD) and _docs(world, "b.md") == old_b
    assert indices._alias_targets(world) == [old_index] and _physicals(world) == [old_index]
    assert not _write_blocked(old_index)
    assert not [p for m, p in spy.log if p.startswith(f"/{old_index}/_bulk")]
    again = doc_replace.replace_documents(world, docs, row=row_for(world), content_sig=_SIG)
    assert "error" not in again and again["chunks"] == 9
    assert _docs(world, "a.md") == _ids("a.md", _NEW) and _docs(world, "b.md") == _ids("b.md", texts["b.md"])
    assert _docs(world, "c.md") == {k: v for k, v in others.items() if k.startswith("c.md")}
