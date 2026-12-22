"""`es.doc_replace.replace_documents`（索引の複製の中で文書を入れ替えて別名を切り替える）の単体試験。外部境界 `_req` だけ偽の ES へ差し替える。"""
from __future__ import annotations

import urllib.error

import pytest

from sherpa import corpus_docs
from sherpa.es import base, doc_chunks, embed_fill as es_embed_fill, missing_vectors, indices, doc_replace as es_doc_replace
from tests._replace_row import offline_row
from _es_doc_fake import CONTENT_SIG, DocEs, chunk, patch_env

_OLD = {"a.md#1": {"doc_id": "a.md", "text": "古い1"}, "a.md#2": {"doc_id": "a.md", "text": "古い2"},
        "b.md#1": {"doc_id": "b.md", "text": "ほか"}}


def _run(monkeypatch, tmp_path, new_chunks, *, setup=None, ec=None):
    es = DocEs(docs=_OLD)
    patch_env(monkeypatch, tmp_path, es, new_chunks, ec=ec)
    if setup:
        setup(es)
    r = es_doc_replace.replace_documents("w", [("a.md", tmp_path / "a.md")], content_sig=CONTENT_SIG, row=offline_row("w"))
    return es, r


def _untouched(es: DocEs) -> None:
    """公開中の索引は古い断片のまま・書き込み禁止は外れ・複製は残っていない。"""
    assert es.aliases[es.alias] == es.first and list(es.indices) == [es.first]
    assert es.visible("a.md") == {"a.md#1", "a.md#2"} and es.visible("b.md") == {"b.md#1"}
    assert es.indices[es.first]["block"] is False and es.first not in es.bulk_to


def test_replace_swaps_a_clone_and_never_writes_to_the_live_index(monkeypatch, tmp_path):
    es, r = _run(monkeypatch, tmp_path, [chunk("a.md", 2, "新しい2"), chunk("a.md", 3)])
    assert r == {"available": True, "chunks": 2, "deleted": 1, "embedded": 0, "reused": 0, "doc_count": 3}
    now = es.aliases[es.alias]
    assert now != es.first and list(es.indices) == [now] and set(es.bulk_to) == {now}
    assert es.visible("a.md") == {"a.md#2", "a.md#3"} and es.visible("b.md") == {"b.md#1"}
    assert es.indices[now]["meta"]["doc_count"] == 3 and es.indices[now]["block"] is False


def test_replace_with_zero_new_chunks_removes_the_old_ones(monkeypatch, tmp_path):
    es, r = _run(monkeypatch, tmp_path, [])
    assert r["chunks"] == 0 and r["deleted"] == 2 and r["doc_count"] == 1
    assert es.visible("a.md") == set() and es.visible("b.md") == {"b.md#1"}


@pytest.mark.parametrize("name,setup,error", [
    ("bulk", lambda es: es.fail.append(("POST", "/_bulk", urllib.error.URLError("down"))), "bulk_failed"),
    ("clone", lambda es: es.fail.append(("POST", "/_clone/", urllib.error.URLError("down"))), "clone_failed"),
    ("scan", lambda es: es.fail.append(("POST", "scroll=", urllib.error.URLError("down"))), "search_failed"),
    ("swap_refused", lambda es: es.fail.append(("POST", "/_aliases", urllib.error.HTTPError("/_aliases", 400, "e", {}, None))),
     "alias_swap_failed"),
])
def test_failure_discards_the_clone_and_leaves_the_live_index(monkeypatch, tmp_path, name, setup, error):
    es, r = _run(monkeypatch, tmp_path, [chunk("a.md", 3)], setup=setup)
    assert r == {"available": True, "error": error}
    _untouched(es)


def test_count_mismatch_is_verify_failed_and_discards_the_clone(monkeypatch, tmp_path):
    from sherpa.es import doc_replace
    real = doc_replace._count
    monkeypatch.setattr(doc_replace, "_count", lambda idx, q: real(idx, q) + (1 if "exists" in str(q) else 0))   # ベクトルつきの数だけずらす
    es, r = _run(monkeypatch, tmp_path, [chunk("a.md", 3)])
    assert r == {"available": True, "error": "verify_failed"}
    _untouched(es)


def test_unconfirmed_swap_keeps_both_indices(monkeypatch, tmp_path):
    es, r = _run(monkeypatch, tmp_path, [chunk("a.md", 3)], setup=lambda es: setattr(es, "drop_swap_effect", True))
    assert r == {"available": True, "error": "alias_swap_unknown"}
    assert es.aliases[es.alias] == es.first and len(es.indices) == 2   # 複製も元の索引も消さない
    assert es.visible("a.md") == {"a.md#1", "a.md#2"}


def test_embedding_failure_discards_the_clone(monkeypatch, tmp_path):
    from sherpa import embeddings
    from sherpa.es import embed_fill
    monkeypatch.setattr(embed_fill, "_embed_fill", lambda world, texts, ec, *a, **k: ([None] * len(texts), 0, 0))
    meta = {"embed_provider": "p", "embed_model": "m", "dim": 3, "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID,
            "quant": embeddings.ES_VECTOR_QUANT}
    es, r = _run(monkeypatch, tmp_path, [chunk("a.md", 3)], ec={"provider": "p", "model": "m", "dim": 3},
                 setup=lambda es: es.indices[es.first]["meta"].update(meta))
    assert r == {"available": True, "error": "embedding_failed"}
    _untouched(es)


def test_write_block_and_clone_helpers(monkeypatch):
    from sherpa import es_publish
    es = DocEs()
    monkeypatch.setattr(base, "_req", es.req)
    assert es_publish.clone_index(es.first, "dst") is False            # 書き込み禁止にしていない索引は複製できない
    assert es_publish.set_write_block(es.first, True) and es.indices[es.first]["block"] is True
    assert es_publish.clone_index(es.first, "dst") is True and es.indices["dst"]["block"] is False
    assert es_publish.set_write_block(es.first, False) and es.indices[es.first]["block"] is False


def test_fill_missing_vectors_lifts_a_leftover_write_block_before_writing(monkeypatch):
    from sherpa import embeddings, es_publish
    calls: list = []
    monkeypatch.setattr(es_embed_fill, "_embed_failed_at", {})
    monkeypatch.setattr(base, "available", lambda: True)
    monkeypatch.setattr(missing_vectors, "count_missing_vectors", lambda w: 3)
    monkeypatch.setattr(base, "_embed_system_settings_snapshot", lambda: {})
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: {"provider": "p", "model": "m", "dim": 3})
    monkeypatch.setattr(indices, "_index_meta", lambda w, idx=None: {"ingest_no": 5})
    monkeypatch.setattr(es_publish, "embed_feature_matches", lambda ec, meta: True)
    monkeypatch.setattr(es_publish, "set_write_block", lambda idx, on: calls.append(("block", idx, on)) or True)
    monkeypatch.setattr(base, "_req", lambda m, p, b=None, **kw: calls.append(("req", p)) or (_ for _ in ()).throw(RuntimeError("stop")))
    assert missing_vectors.fill_missing_vectors("w", ingest_no=5)["error"] == "fill_failed"
    assert calls[0] == ("block", base._index("w"), False) and calls[1][0] == "req"


def test_fill_final_count_unavailable_then_recovers(monkeypatch):
    from sherpa import embeddings, es_publish
    from sherpa.ingest.runs.es_step import _with_fill

    monkeypatch.setattr(es_embed_fill, "_embed_failed_at", {})
    monkeypatch.setattr(base, "available", lambda: True)
    monkeypatch.setattr(base, "_embed_system_settings_snapshot", lambda: {})
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: {"provider": "p", "model": "m", "dim": 3})
    monkeypatch.setattr(indices, "_index_meta", lambda w, idx=None: {"ingest_no": 5})
    monkeypatch.setattr(es_publish, "embed_feature_matches", lambda ec, meta: True)
    counts = iter([{"count": 1}, {"_shards": {"failed": 1}, "count": 0}, {"count": 0}])

    def req(method, path, *args, **kwargs):
        return next(counts) if path.endswith("/_count") else {"hits": {"hits": []}}

    monkeypatch.setattr(base, "_req", req)
    result = missing_vectors.fill_missing_vectors("w", ingest_no=5)
    assert result["missing"] is None and result["error"] == "count_failed"
    assert _with_fill({"vectors_missing": 1}, result, "w") == {"error": "fill_count_failed"}
    assert missing_vectors.fill_missing_vectors("w", ingest_no=5)["missing"] == 0


def test_cache_cleanup_requires_complete_search(monkeypatch):
    responses = iter([{"timed_out": True, "hits": {"hits": []}}, {"hits": {"hits": []}}])
    monkeypatch.setattr(base, "_req", lambda *a: next(responses))
    assert es_doc_replace._text_used_elsewhere("idx", ["a"], "text")
    assert not es_doc_replace._text_used_elsewhere("idx", ["a"], "text")


def test_multi_document_replace_resolves_the_folder_importance_once(monkeypatch, tmp_path):
    """複数の文書をまとめた入れ替えでも、資料フォルダの木を歩く重要度の解決は 1 回だけ（文書の数に比例しない）。"""
    from sherpa.ingest import importance
    es = DocEs(docs=_OLD)
    patch_env(monkeypatch, tmp_path, es, [])
    calls: list = []
    monkeypatch.setattr(importance, "resolve_for_world", lambda *a, **k: calls.append(1) or {})
    docs = [(f"d{i}.md", tmp_path / f"d{i}.md") for i in range(5)]
    es_doc_replace.replace_documents("w", docs, content_sig=CONTENT_SIG, row=offline_row("w"))
    assert calls == [1]


def test_later_document_unreadable_discards_the_clone_and_leaves_the_live_index(monkeypatch, tmp_path):
    """まとめた入れ替えで後の文書が読めなければ、前の文書を送った複製を捨て、公開中の索引は古い断片のまま。"""
    from sherpa.es import doc_chunks
    es = DocEs(docs=_OLD)
    patch_env(monkeypatch, tmp_path, es, [])
    monkeypatch.setattr(corpus_docs, "iter_world_documents",
                        lambda w, **kw: [{"name": kw["files"][0][1], "md_path": None, "top_scope": "t", "branch": "office"}])
    monkeypatch.setattr(doc_chunks, "_iter_doc_chunk_records",
                        lambda world, d, *a, **k: (iter([chunk("a.md", 3)]), None) if d["name"] == "a.md"
                        else (None, {"doc": d["name"], "reason": "text_read_failed"}))
    r = es_doc_replace.replace_documents("w", [("a.md", tmp_path / "a.md"), ("b.md", tmp_path / "b.md")],
                                         content_sig=CONTENT_SIG, row=offline_row("w"))
    assert r == {"available": True, "error": "chunk_read_failed"}
    assert any("/_clone/" in p for _m, p, _b in es.log)                   # 複製を作ってから読んで止まった
    _untouched(es)


# ---- ディスクの空き（外部境界: ES のデータ置き場の空き・埋め込みキャッシュの置き場の `shutil.disk_usage`） ----

_GIB, _MIB = 1024 ** 3, 1024 ** 2


def _cache_free(monkeypatch, tmp_path, free: dict) -> None:
    import shutil
    from sherpa import worlds
    monkeypatch.setattr(worlds, "semantic_dir", lambda w: tmp_path / "semantic" / w)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: type("U", (), {"free": free["cache"]})())


def _replace_in_run(tmp_path):
    from sherpa.ingest import background
    background.bind_run(1)
    try:
        return es_doc_replace.replace_documents("w", [("a.md", tmp_path / "a.md")], content_sig=CONTENT_SIG,
                                                row=offline_row("w"))
    finally:
        background.unbind_run()


@pytest.mark.parametrize("cache", [100 * _MIB, 8 * _GIB], ids=["cache_on_another_disk", "cache_on_the_same_disk"])
def test_short_space_stops_before_cloning_and_resumes_once_space_returns(monkeypatch, tmp_path, cache):
    """旧索引 2GiB・ES の空き 8GiB では、埋め込みキャッシュの置き場が別（空き 100MiB）でも共通（空き 8GiB）でも、
    複製を作らずに空きの不足で止まり、公開中の索引は変わらない。空きを戻すと入れ替えきる。"""
    from sherpa.ingest import background
    es = DocEs(docs=_OLD)
    es.size, es.free = 2 * _GIB, 8 * _GIB
    free = {"cache": cache}
    patch_env(monkeypatch, tmp_path, es, [chunk("a.md", 3)])
    _cache_free(monkeypatch, tmp_path, free)
    with pytest.raises(background.LowDiskStop):
        _replace_in_run(tmp_path)
    _untouched(es)
    assert not any("/_clone/" in p for _m, p, _b in es.log)
    es.free = _GIB                                                        # run の外は ES の空きが索引の大きさに満たないときだけ断る
    assert es_doc_replace.replace_documents("w", [("a.md", tmp_path / "a.md")], content_sig=CONTENT_SIG,
                                            row=offline_row("w")) == {"available": True, "error": "insufficient_space"}
    _untouched(es)
    es.free, free["cache"] = 50 * _GIB, 50 * _GIB
    assert _replace_in_run(tmp_path)["chunks"] == 1
    assert es.visible("a.md") == {"a.md#3"} and es.visible("b.md") == {"b.md#1"}


def test_outside_the_run_no_free_space_floor_and_no_cache_lookup_without_embedding(monkeypatch, tmp_path):
    """run の外の直接の呼び出しは下限を課さず、ES の空きが索引の大きさ以上なら入れ替える（埋め込みキャッシュの置き場も照会しない）。
    run の中でも、埋め込みを使わないときは埋め込みキャッシュの置き場の空きを照会しない。"""
    import shutil
    from sherpa.es import checkpoints
    from sherpa.ingest import background
    es = DocEs(docs=_OLD)
    es.size, es.free = 2 * _GIB, 3 * _GIB
    patch_env(monkeypatch, tmp_path, es, [chunk("a.md", 3)])

    def no_lookup(path):
        raise AssertionError(f"空きの照会: {path}")

    monkeypatch.setattr(shutil, "disk_usage", no_lookup)
    assert es_doc_replace.replace_documents("w", [("a.md", tmp_path / "a.md")], content_sig=CONTENT_SIG,
                                            row=offline_row("w"))["chunks"] == 1
    assert es.visible("a.md") == {"a.md#3"}
    es.free = 50 * _GIB
    background.bind_run(1)
    try:
        assert checkpoints._replace_space_point("w", 2 * _GIB, embedding=False) is None
    finally:
        background.unbind_run()


def test_space_running_out_between_sends_stops_and_discards_the_clone(monkeypatch, tmp_path):
    """送る単位の間に埋め込みキャッシュの置き場の空きが減ったら、次の単位を送る前に止まり、複製を捨てて公開中の索引は変わらない。"""
    from sherpa.ingest import background
    es = DocEs(docs=_OLD)
    free = {"cache": 50 * _GIB}
    n = es_embed_fill._EMBED_FLUSH_CHUNKS

    def chunks():
        for i in range(n):
            yield chunk("a.md", i + 10)
        free["cache"] = _GIB                                # 1 つ目の単位を読み終えた後に空きが減る
        yield chunk("a.md", n + 10)

    patch_env(monkeypatch, tmp_path, es, [])
    monkeypatch.setattr(doc_chunks, "_iter_doc_chunk_records", lambda *a, **k: (chunks(), None))
    _cache_free(monkeypatch, tmp_path, free)
    with pytest.raises(background.LowDiskStop):
        _replace_in_run(tmp_path)
    assert any("/_clone/" in p for _m, p, _b in es.log) and free["cache"] == _GIB   # 1 つ目の単位を送り手へ渡した後で止まった
    _untouched(es)
