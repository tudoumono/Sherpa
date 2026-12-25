"""bulk 送信のバッチ化と失敗時の後始末・起動時設定。"""
from __future__ import annotations

import json

import _fresh_import as FI
import pytest
from _es_index_meta import _doc, _index_env, _path_rules_without_db, missing_alias

from sherpa import es_publish
from sherpa.es import base as es_base
from sherpa.es import build, indices
from sherpa.es import bulk as es_bulk
from sherpa.es import freshness as es_freshness
from tests._replace_row import offline_row

# ---- import-time 定数（実プロセスを新規に起こして検証） ----

def _import_all_constants_script() -> str:
    return (
        "import json\n"
        "from sherpa import embeddings; from sherpa.es import base, bulk, doc_chunks, rag_chunks, search\n"
        "captured = {}\n"
        "def fake_req(method, path, body=None, **kw):\n"
        "    captured['body'] = captured.get('body') if path.startswith('/_alias/') else body\n"
        "    return {'hits': {'hits': []}}\n"
        "base._req = fake_req\n"
        "base.available = lambda: True\n"
        "embeddings.cfg = lambda settings=None, **kw: None\n"
        "out = {\n"
        "    '_CHUNK_LINES': doc_chunks._CHUNK_LINES,\n"
        "    '_HYBRID_WEIGHT': search._HYBRID_WEIGHT,\n"
        "    '_ES_SEARCH_K_MAX': search._ES_SEARCH_K_MAX,\n"
        "    '_RAG_CHUNKS_MAX_ROWS': rag_chunks._RAG_CHUNKS_MAX_ROWS,\n"
        "    '_RAG_CHUNKS_LINE_CAP_BYTES': rag_chunks._RAG_CHUNKS_LINE_CAP_BYTES,\n"
        "    '_RAG_MD_FILE_CAP_BYTES': rag_chunks._RAG_MD_FILE_CAP_BYTES,\n"
        "    '_RAG_CHUNK_SEARCH_TEXT_MAX_CHARS': rag_chunks._RAG_CHUNK_SEARCH_TEXT_MAX_CHARS,\n"
        "    '_ES_BULK_BATCH_MAX_DOCS': bulk._ES_BULK_BATCH_MAX_DOCS,\n"
        "    '_ES_BULK_BATCH_MAX_BYTES': bulk._ES_BULK_BATCH_MAX_BYTES,\n"
        "}\n"
        "search.search('w', 'query', scope_paths=__import__('sherpa.scope_sel', fromlist=['ALL']).ALL, k=999)\n"
        "out['size_default_k'] = captured['body']['size']\n"
        "for _req_k, _ceil in ((45, 1000), (67, 1000), (90, 1000), (2000, 1000)):\n"
        "    search.search('w', 'query', scope_paths=__import__('sherpa.scope_sel', fromlist=['ALL']).ALL, k=_req_k, k_ceiling=_ceil)\n"
        "    out[f'size_k{_req_k}_ceiling{_ceil}'] = captured['body']['size']\n"
        "print(json.dumps(out))\n"
    )


def test_env_constants_fresh_import_all_unset_is_default():
    out = json.loads(FI.run_script(_import_all_constants_script(), env={}).splitlines()[-1])
    assert out["_CHUNK_LINES"] == 40
    assert out["_HYBRID_WEIGHT"] == 0.5
    assert out["_ES_SEARCH_K_MAX"] == 50
    assert out["_RAG_CHUNKS_MAX_ROWS"] == 200000
    assert out["_RAG_CHUNKS_LINE_CAP_BYTES"] == 1024 * 1024
    assert out["_RAG_MD_FILE_CAP_BYTES"] == 256 * 1024 * 1024
    assert out["_RAG_CHUNK_SEARCH_TEXT_MAX_CHARS"] == 20000
    assert out["_ES_BULK_BATCH_MAX_DOCS"] == 2000
    assert out["_ES_BULK_BATCH_MAX_BYTES"] == 8 * 1024 * 1024
    assert out["size_default_k"] == 50                       # k=999 は既定の床へクランプ
    assert out["size_k45_ceiling1000"] == 45                  # k_ceiling があれば床を迂回する
    assert out["size_k67_ceiling1000"] == 67
    assert out["size_k90_ceiling1000"] == 90
    assert out["size_k2000_ceiling1000"] == 1000             # k_ceiling 自体でクランプ


# ---- bulk バッチ化 ----

def _pairs(batches) -> int:
    return [len(b.strip().split("\n")) // 2 for b in batches]


def test_bulk_batches_splits_by_doc_count(monkeypatch):
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_DOCS", 2)
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_BYTES", 10 * 1024 * 1024)
    ids = [f"id{i}" for i in range(5)]
    batches = es_bulk._bulk_batches(ids, [{"doc_id": "d", "text": f"t{i}"} for i in range(5)], {})
    assert _pairs(batches) == [2, 2, 1]
    seen_ids = []
    for b in batches:
        lines = b.strip().split("\n")
        seen_ids.extend(json.loads(lines[i])["index"]["_id"] for i in range(0, len(lines), 2))
    assert seen_ids == ids


def test_bulk_batches_splits_by_byte_size(monkeypatch):
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_DOCS", 1000)
    ids = [f"id{i}" for i in range(4)]
    bodies = [{"doc_id": "d", "text": "x" * 80} for _ in range(4)]
    pair_bytes = (len(json.dumps({"index": {"_id": ids[0]}}).encode("utf-8"))
                  + len(json.dumps(bodies[0], ensure_ascii=False).encode("utf-8")) + 2)
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_BYTES", pair_bytes * 2)
    assert _pairs(es_bulk._bulk_batches(ids, bodies, {})) == [2, 2]


def test_bulk_batches_oversized_single_chunk_gets_own_batch(monkeypatch):
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_DOCS", 1000)
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_BYTES", 50)
    batches = es_bulk._bulk_batches(["a", "b"], [{"doc_id": "d", "text": "x" * 500},
                                                   {"doc_id": "d", "text": "y" * 500}], {})
    assert _pairs(batches) == [1, 1]


def test_bulk_batches_applies_embedding_from_vec_by_idx(monkeypatch):
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_DOCS", 1000)
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_BYTES", 10 * 1024 * 1024)
    batches = es_bulk._bulk_batches(["a", "b"], [{"doc_id": "d", "text": "t1"}, {"doc_id": "d", "text": "t2"}],
                                     {0: [0.1, 0.2]})
    docs = [json.loads(ln) for b in batches for i, ln in enumerate(b.strip().split("\n")) if i % 2 == 1]
    assert docs[0].get("embedding") == [64, 127] and "embedding" not in docs[1]


def test_bulk_batches_with_vectors_keep_the_json_text_and_byte_limit(monkeypatch):
    vec = [*range(-127, 128)]
    ids = ["資料/甲.md#1", "資料/甲.md#2"]
    bodies = [{"doc_id": "甲", "text": '引用"と\n改行}'}, {"doc_id": "乙", "text": "本文"}]
    pairs = [json.dumps({"index": {"_id": i}}) + "\n" + json.dumps({**b, "embedding": vec}, ensure_ascii=False) + "\n"
             for i, b in zip(ids, bodies)]
    total = sum(len(p.encode("utf-8")) for p in pairs)
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_BYTES", total)
    assert es_bulk._bulk_batches(ids, bodies, {0: vec, 1: vec}) == ["".join(pairs)]
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_BYTES", total - 1)
    assert es_bulk._bulk_batches(ids, bodies, {0: vec, 1: vec}) == pairs


def _multi_chunk_world(monkeypatch, n: int):
    _index_env(monkeypatch, [_doc(f"d{i}.md") for i in range(n)], read=lambda w, d: "本文1行のみ")
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_DOCS", 1)


def test_index_world_sends_multiple_bulk_batches_refresh_only_last(monkeypatch):
    _multi_chunk_world(monkeypatch, 3)
    calls = []

    def fake_req(method, path, body=None, **kw):
        if "_bulk" in str(path):
            calls.append((path, body))
        return {}

    monkeypatch.setattr(es_base, "_req", fake_req)
    r = build.index_world("w", row=offline_row("w"))
    assert r["indexed"] == 3 and r["chunks"] == 3 and r.get("error") is None
    assert [p.endswith("?refresh=true") for p, _ in calls] == [False, False, True]
    assert all(len(body.strip().split("\n")) == 2 for _, body in calls)


def test_index_world_bulk_in_parallel_and_refresh_after_all_in_flight(monkeypatch):
    import threading
    import time

    _multi_chunk_world(monkeypatch, 6)
    lock = threading.Lock()
    state = {"now": 0, "peak": 0, "done": 0, "done_at_refresh": None, "timeouts": set()}

    def fake_req(method, path, body=None, **kw):
        if "_bulk" not in str(path):
            return {}
        state["timeouts"].add(kw.get("timeout"))
        refresh = str(path).endswith("?refresh=true")
        with lock:
            if refresh:
                state["done_at_refresh"] = state["done"]
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        time.sleep(0.05)
        with lock:
            state["now"] -= 1
            state["done"] += 1
        return {}

    monkeypatch.setattr(es_base, "_req", fake_req)
    r = build.index_world("w", row=offline_row("w"))
    assert r["chunks"] == 6 and r.get("error") is None
    assert state["peak"] > 1                      # 直列に戻っていない
    assert state["done_at_refresh"] == 5          # refresh 付きは、先に出した 5 本が全部終わってから
    assert state["timeouts"] == {es_base._TIMEOUT * es_bulk._ES_BULK_PARALLEL}   # 同時に送る分だけ待ちの上限を延ばす


@pytest.mark.parametrize("failure,error", [("raise", "bulk_failed"), ("item_errors", "bulk_errors")])
def test_index_world_partial_batch_failure_discards_building_index_only(monkeypatch, failure, error, tmp_path):
    from sherpa import worlds
    monkeypatch.setattr(worlds, "derived_dir", lambda w: tmp_path / w)
    _multi_chunk_world(monkeypatch, 3)
    delete_calls = []
    monkeypatch.setattr(es_publish, "delete_world", lambda w: delete_calls.append(w) or True)
    discarded = []
    monkeypatch.setattr(build, "_discard_building", lambda w: discarded.append(w))
    call_n = {"n": 0}

    def fake_req(method, path, body=None, **kw):
        if isinstance(path, str) and "_bulk" in path:
            call_n["n"] += 1
            if call_n["n"] == 2:
                if failure == "raise":
                    raise RuntimeError("network failure mid-batch")
                return {"errors": True}
        return {}

    monkeypatch.setattr(es_base, "_req", fake_req)
    r = build.index_world("w", row=offline_row("w"))
    embed_metrics = r.pop("embed_metrics")
    assert r == {"available": True, "indexed": 0, "chunks": 0, "error": error, "rag_degraded": 0}
    assert embed_metrics["available"] is False
    assert embed_metrics["unavailable_reason"] == "embedding_disabled"
    assert call_n["n"] == 2                                       # 3 バッチ目は送らない
    assert delete_calls == []                                     # 古い索引（エイリアス）は消さない
    assert discarded == ["w"]                                     # 作りかけの物理索引だけ捨てる


def test_index_world_single_batch_default_thresholds_still_refreshes(monkeypatch):
    bulk = _index_env(monkeypatch, [_doc("a.md"), _doc("b.md")], read=lambda w, d: "本文")
    assert build.index_world("w", row=offline_row("w")).get("error") is None
    assert bulk.paths == [f"/{es_base._index('w')}/_bulk?refresh=true"]


# ---- bulk 途中失敗の後始末（作りかけの物理索引だけを捨てる） ----

def test_discard_building_deletes_only_the_physical_index_in_progress(monkeypatch):
    sent = []

    def req(method, path, body=None, **kw):
        sent.append((method, path))
        if path.startswith("/_alias/"):
            raise missing_alias(path)
        return {}

    monkeypatch.setattr(es_base, "_req", req)
    indices._building["w"] = es_base._index("w") + "-g123"
    build._discard_building("w")
    assert [x for x in sent if x[0] == "DELETE"] == [("DELETE", "/" + es_base._index("w") + "-g123")]
    build._discard_building("w")                               # 2 回目は何もしない
    assert len([x for x in sent if x[0] == "DELETE"]) == 1


def test_discard_building_never_touches_the_alias_name_and_swallows_errors(monkeypatch):
    called = []
    monkeypatch.setattr(es_base, "_req", lambda *a, **k: called.append(a) or {})
    indices._building["w"] = es_base._index("w")                # 差し替えで物理索引を作っていない場合
    build._discard_building("w")
    assert called == []

    def boom(*a, **k):
        raise RuntimeError("es down")

    monkeypatch.setattr(es_base, "_req", boom)
    indices._building["w"] = es_base._index("w") + "-g1"
    build._discard_building("w")                               # 例外を漏らさない


def test_content_sig_written_only_after_all_batches_succeed(monkeypatch):
    _index_env(monkeypatch)
    emeta_at_create = {}

    def fake_ensure_index(w, dim=None, emeta=None):
        emeta_at_create.update(emeta or {})
        return True

    monkeypatch.setattr(indices, "ensure_index", fake_ensure_index)
    confirmed = []
    monkeypatch.setattr(es_freshness, "_confirm_content_sig", lambda w, sig, idx=None, **kw: confirmed.append(sig))
    build.index_world("w", content_sig="c1", row=offline_row("w"))
    assert "content_sig" not in emeta_at_create
    assert confirmed == ["c1"]


def test_content_sig_not_confirmed_when_a_batch_fails(monkeypatch):
    _index_env(monkeypatch, [_doc("a.md", branch="office")], read=lambda w, d: "本文")
    confirmed = []
    monkeypatch.setattr(es_freshness, "_confirm_content_sig", lambda w, sig, idx=None, **kw: confirmed.append(sig))

    def boom(method, path, body=None, ndjson=False):
        raise RuntimeError("bulk down")

    monkeypatch.setattr(es_base, "_req", boom)
    assert build.index_world("w", content_sig="c1", row=offline_row("w")).get("error") == "bulk_failed"
    assert confirmed == []


def test_bulk_exception_is_logged_once_with_type_and_short_message(monkeypatch, caplog, tmp_path):
    from sherpa import worlds
    monkeypatch.setattr(worlds, "derived_dir", lambda w: tmp_path / w)
    _multi_chunk_world(monkeypatch, 3)
    monkeypatch.setattr(es_publish, "delete_world", lambda w: True)
    monkeypatch.setattr(build, "_discard_building", lambda w: None)

    def fake_req(method, path, body=None, **kw):
        if isinstance(path, str) and "_bulk" in path:
            raise ConnectionError("connection refused\n" + "x" * 1000)
        return {}

    monkeypatch.setattr(es_base, "_req", fake_req)
    with caplog.at_level("WARNING", logger="sherpa"):
        assert build.index_world("w", row=offline_row("w")).get("error") == "bulk_failed"
    lines = [r for r in caplog.records if "ES への登録に失敗しました" in r.getMessage()]
    assert len(lines) == 1 and lines[0].exc_info is None
    msg = lines[0].getMessage()
    assert "ConnectionError" in msg and "connection refused" in msg and "\n" not in msg and len(msg) < 400
