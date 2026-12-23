"""索引時の埋め込み・再開・キャッシュの剪定。"""
from __future__ import annotations

from array import array
from pathlib import Path

import pytest
from _es_index_meta import _EC, _F32_013, _Bulk, _doc, _index_env, _path_rules_without_db

from sherpa import embeddings, es_publish
from sherpa import worlds as sherpa_worlds
from sherpa.es import build, embed_cache, embed_fill, embed_keep, indices
from sherpa.es import freshness as es_freshness
from tests._replace_row import offline_row


@pytest.mark.parametrize("branch,text,expect_embed_calls", [
    ("source", "コード本文", False),    # 純コード world は embed 対象 0 件でも素性を書く
    ("office", "資料本文", True),       # 埋め込みが全部失敗しても素性を書く（ベクトル無しで入れ、後で足す）
], ids=["pure_code_world", "all_embeds_fail"])
def test_embed_features_recorded_even_when_embedding_fails(monkeypatch, branch, text, expect_embed_calls):
    docs = [_doc("a.cbl" if branch == "source" else "設計.md", branch=branch)]
    bulk = _index_env(monkeypatch, docs, read=lambda w, d: text)
    monkeypatch.setattr(es_freshness, "_arms_config_sig", lambda: "sig-A")
    ec = {"provider": "openai", "model": "text-embedding-3-small", "dim": 1536}
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: ec)
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)
    monkeypatch.setattr(sherpa_worlds, "semantic_dir", lambda w: Path(es_publish.__file__).parent / "_unused")
    calls = []

    def fake_fill(world, texts, ec_, guard=None, **kw):
        calls.append(texts)
        return [None] * len(texts), 0, 0

    monkeypatch.setattr(embed_fill, "_embed_fill", fake_fill)
    monkeypatch.setattr(embed_cache, "_live_keys_reset", lambda w: None)
    monkeypatch.setattr(embed_cache, "_live_keys_add", lambda w, keys: None)
    monkeypatch.setattr(embed_cache, "_prune_embed_cache", lambda w, valid_keys=None, **k: None)
    monkeypatch.setattr(embed_cache, "_embed_cache_lookup_batch", lambda w, keys, dim: {})
    store: dict = {}

    def fake_ensure_index(w, dim=None, emeta=None):
        store.clear()
        store.update(emeta or {})
        return True

    monkeypatch.setattr(indices, "ensure_index", fake_ensure_index)
    monkeypatch.setattr(es_freshness, "_confirm_content_sig",
                        lambda w, sig, idx=None, **kw: store.__setitem__("content_sig", sig) if sig else None)
    r = build.index_world("w", content_sig="c1", row=offline_row("w"))
    assert r.get("error") is None
    assert bool(calls) is expect_embed_calls
    assert store["embed_provider"] == "openai" and store["dim"] == 1536
    if expect_embed_calls:
        assert r["vectors_missing"] == 1 and r["embed_degraded"] is True and r["vectors"] is False
        assert [b["vector_status"] for b in bulk.bodies] == ["missing"]
    monkeypatch.setattr(indices, "_index_meta", lambda w: dict(store))
    monkeypatch.setattr(indices, "count", lambda w: 1)
    monkeypatch.setattr(indices, "_index_kind", lambda w: "alias")
    assert es_freshness.needs_reindex("w", "c1") is False           # ベクトル無しのチャンクがあることは作り直しの理由にしない


# ---- EMBED-3: doc 単位ストリーミング化（メモリ有界性・一様 degrade・再開性） ----

def _embed3_world(monkeypatch, tmp_path, n_docs: int, flush_chunks: int) -> _Bulk:
    monkeypatch.setattr(embed_fill, "_EMBED_FLUSH_CHUNKS", flush_chunks)
    docs = [_doc(f"d{i}.md", branch="office") for i in range(n_docs)]
    return _index_env(monkeypatch, docs, read=lambda w, d: f"本文{d['name']}", ec=_EC, tmp_path=tmp_path)


def test_index_world_embed_calls_bounded_by_flush_size_not_world_total(monkeypatch, tmp_path):
    _embed3_world(monkeypatch, tmp_path, n_docs=23, flush_chunks=5)
    call_sizes = []

    def fake_embed(texts, ec, **kw):
        call_sizes.append(sum(t not in embed_keep.REF_TEXTS for t in texts))   # 宛先の確かめの決まった文は数えない
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(embeddings, "embed", fake_embed)
    assert build.index_world("w", row=offline_row("w")).get("error") is None
    assert call_sizes and max(call_sizes) <= 5
    assert sum(call_sizes) == 23


def test_index_world_records_embedding_wall_and_api_metrics(monkeypatch, tmp_path):
    _embed3_world(monkeypatch, tmp_path, n_docs=2, flush_chunks=5)

    def fake_embed(texts, ec, **kw):
        kw["metrics"].update({"api_calls": 2, "api_cumulative_ms": 12.4,
                              "input_tokens": 17})
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(embeddings, "embed", fake_embed)
    r = build.index_world("w", row=offline_row("w"))

    metrics = r["embed_metrics"]
    assert metrics["bundle_count"] == 2 and metrics["distinct_inputs"] == 2
    assert metrics["new"] == 2 and metrics["new_input_tokens"] == 17
    assert metrics["api_calls"] == 2 and metrics["api_cumulative_ms"] == 12
    assert sum(metrics["wall_ms"][key] for key in ("api_wait", "cache_lookup", "other")) == metrics["wall_ms"]["total"]
    assert metrics["wall_ms"]["total"] == r["embed_elapsed_ms"]
    assert metrics["reused"]["unavailable_reason"] == "embed_cache_does_not_store_source_path"


def test_embed_fill_bundle_count_adds_inputs_not_calls(monkeypatch):
    monkeypatch.setattr(embed_cache, "_embed_cache_lookup_batch", lambda world, keys, dim, **kw: {})
    monkeypatch.setattr(embed_cache, "_embed_cache_write_batch", lambda world, new_map, q_map: None)
    monkeypatch.setattr(embeddings, "embed",
                        lambda texts, ec, **kw: [[0.1, 0.2, 0.3] for _ in texts])
    metrics: dict = {}
    embed_fill._embed_fill("w", ["a", "b"], _EC, metrics=metrics)
    assert metrics["bundle_count"] == 2
    embed_fill._embed_fill("w", ["c"], _EC, metrics=metrics)
    assert metrics["bundle_count"] == 3


def test_index_world_embed_partial_failure_marks_only_the_failed_group_missing(monkeypatch, tmp_path):
    bulk = _embed3_world(monkeypatch, tmp_path, n_docs=8, flush_chunks=3)
    call_n = {"n": 0}

    def fake_embed(texts, ec, **kw):
        call_n["n"] += 1
        return None if call_n["n"] == 2 else [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(embeddings, "embed", fake_embed)
    r = build.index_world("w", row=offline_row("w"))
    assert r.get("error") is None and r["vectors"] is True and "embed_degraded" not in r
    assert len(bulk.bodies) == 8
    missing = [b for b in bulk.bodies if b.get("vector_status") == "missing"]
    assert len(missing) == r["vectors_missing"] == 3             # 失敗したまとまり（3 件）だけ
    assert all("embedding" not in b for b in missing)
    assert all(b.get("embedding") == _F32_013 for b in bulk.bodies if b.get("vector_status") != "missing")


def test_index_world_resumes_embed_cache_across_failed_and_retried_runs(monkeypatch, tmp_path):
    _embed3_world(monkeypatch, tmp_path, n_docs=8, flush_chunks=3)
    seen: list = []
    fail_second = {"on": True}

    def fake_embed(texts, ec, **kw):
        seen.append(list(texts))
        if fail_second["on"] and len(seen) == 2:
            return None
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(embeddings, "embed", fake_embed)
    assert build.index_world("w", row=offline_row("w"))["vectors_missing"] == 3
    fail_second["on"] = False
    seen.clear()
    r = build.index_world("w", row=offline_row("w"))
    assert r["vectors"] is True and "vectors_missing" not in r
    assert sum(len(t) for t in seen) == 3                        # 1 回目に成功したまとまり分はキャッシュヒット


def test_embed_guard_stops_calling_the_destination_after_consecutive_failures(monkeypatch, tmp_path):
    """送り先が全く使えないとき、まとまりごとに再送を使い切る時間を払い続けない。残りは問い合わせずベクトル無しで入れる。"""
    bulk = _embed3_world(monkeypatch, tmp_path, n_docs=30, flush_chunks=3)
    calls = []

    def fake_embed(texts, ec, **kw):
        calls.append(len(texts))
        return None

    monkeypatch.setattr(embeddings, "embed", fake_embed)
    r = build.index_world("w", row=offline_row("w"))
    assert r.get("error") is None and r["embed_degraded"] is True and r["vectors_missing"] == 30
    assert len(calls) == embed_fill._EMBED_GIVE_UP_AFTER
    assert len(bulk.bodies) == 30


# ===== 埋め込みキャッシュ（SQLite）の剪定: 接続障害の fail-loud と容量回収 =====

def _seed_cache(monkeypatch, tmp_path, world: str, n: int) -> Path:
    monkeypatch.setattr(sherpa_worlds, "semantic_dir", lambda w: tmp_path / w / "semantic")
    monkeypatch.setattr(embed_cache.shutil, "disk_usage", lambda p: type("U", (), {"free": 1024 ** 4})())
    embed_cache._embed_cache_write_batch(world, {f"k{i:05d}": [0.5] * 1536 for i in range(n)})
    assert (p := Path(embed_cache._embed_cache_db_path(world))).exists()
    return p


def test_prune_embed_cache_raises_when_existing_db_cannot_be_opened(monkeypatch, tmp_path):
    import sqlite3
    world = "prune-conn-fail"
    _seed_cache(monkeypatch, tmp_path, world, 3)
    real_connect = sqlite3.connect

    def broken_connect(*a, **k):
        raise sqlite3.OperationalError("unable to open database file")
    monkeypatch.setattr(sqlite3, "connect", broken_connect)
    with pytest.raises(OSError):
        embed_cache._prune_embed_cache(world, {"k00000"})
    monkeypatch.setattr(sqlite3, "connect", real_connect)
    embed_cache._delete_embed_cache(world)                            # DB が無ければ何もしない
    embed_cache._prune_embed_cache(world, {"k00000"})


def test_prune_embed_cache_reclaims_disk_after_mass_delete(monkeypatch, tmp_path):
    p = _seed_cache(monkeypatch, tmp_path, "prune-vacuum", 1000)
    before = p.stat().st_size
    embed_cache._prune_embed_cache("prune-vacuum", {"k00000"})
    assert p.stat().st_size < before / 10
    assert embed_cache._embed_cache_lookup_batch("prune-vacuum", ["k00000", "k00001"], 1536).keys() == {"k00000"}


def test_prune_embed_cache_reclaims_free_pages_left_by_failed_vacuum(monkeypatch, tmp_path):
    import sqlite3
    world = "prune-vacuum-retry"
    p = _seed_cache(monkeypatch, tmp_path, world, 1000)
    before = p.stat().st_size
    real_connect = sqlite3.connect

    class _Conn:
        def __init__(self, inner):
            self._c = inner
        def execute(self, sql, *a):
            if sql.strip().upper() == "VACUUM":
                raise sqlite3.OperationalError("database or disk is full")
            return self._c.execute(sql, *a)
        def __getattr__(self, name):
            return getattr(self._c, name)
        def __enter__(self):
            return self._c.__enter__()
        def __exit__(self, *a):
            return self._c.__exit__(*a)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: _Conn(real_connect(*a, **k)))
    embed_cache._prune_embed_cache(world, {"k00000"})                 # VACUUM 失敗は警告のみ・sync を止めない
    monkeypatch.setattr(sqlite3, "connect", real_connect)
    assert embed_cache._embed_cache_lookup_batch(world, ["k00001"], 1536) == {}
    assert p.stat().st_size >= before * 0.9                        # 未回収のまま
    embed_cache._prune_embed_cache(world, {"k00000"})                 # 次回は削除 0 件でも回収する
    assert p.stat().st_size < before / 10


def test_embed_cache_write_recreates_corrupt_db_file(monkeypatch, tmp_path):
    world = "corrupt-db"
    monkeypatch.setattr(sherpa_worlds, "semantic_dir", lambda w: tmp_path / w / "semantic")
    p = embed_cache._embed_cache_db_path(world)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"this is not a sqlite database, just junk bytes long enough to fail header check")
    assert embed_cache._embed_cache_lookup_batch(world, ["k1"], 4) == {}      # 読取側は miss 扱いで壊れた本体を消さない
    assert p.read_bytes().startswith(b"this is not")
    embed_cache._embed_cache_write_batch(world, {"k1": [0.1, 0.2, 0.3, 0.4]})
    assert embed_cache._embed_cache_lookup_batch(world, ["k1"], 4) == {"k1": array("b", [32, 64, 95, 127])}


def test_embed_cache_write_recreates_page_corrupt_db(monkeypatch, tmp_path):
    world = "corrupt-pages"
    p = _seed_cache(monkeypatch, tmp_path, world, 2000)
    raw = bytearray(p.read_bytes())
    for i in range(4096, len(raw)):
        raw[i] = 0xFF
    p.write_bytes(bytes(raw))
    for f in (p.with_name(p.name + "-wal"), p.with_name(p.name + "-shm")):
        f.unlink(missing_ok=True)
    embed_cache._embed_cache_write_batch(world, {"z1": [0.1] * 1536})
    assert embed_cache._embed_cache_lookup_batch(world, ["z1"], 1536) == {"z1": array("b", [127] * 1536)}


def test_prune_embed_cache_tolerates_valid_keys_missing_from_db(monkeypatch, tmp_path):
    """取れなかったチャンクの鍵はキャッシュに無いだけ。剪定は異常にせず、生きていない鍵だけ消す。"""
    world = "prune-missing-keys"
    _seed_cache(monkeypatch, tmp_path, world, 5)
    embed_cache._prune_embed_cache(world, {"k00000", "k00001", "not-in-db"})
    assert set(embed_cache._embed_cache_lookup_batch(world, [f"k{i:05d}" for i in range(5)], 1536)) == {"k00000", "k00001"}


def test_prune_embed_cache_uses_a_table_not_a_python_set(monkeypatch, tmp_path):
    """生きている鍵は `live` 表へ溜めて SQL の差で剪定する（鍵を全部は持たない）。剪定後に `live` 表は残らない。"""
    import sqlite3
    world = "prune-live-table"
    p = _seed_cache(monkeypatch, tmp_path, world, 6)
    embed_cache._live_keys_reset(world)
    embed_cache._live_keys_add(world, ["k00001", "k00003"])
    embed_cache._live_keys_add(world, ["k00003", "k00004"])           # 重複は無視される
    embed_cache._prune_embed_cache(world)
    assert set(embed_cache._embed_cache_lookup_batch(world, [f"k{i:05d}" for i in range(6)], 1536)) == {"k00001", "k00003", "k00004"}
    conn = sqlite3.connect(str(p))
    try:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='live'").fetchone() is None
    finally:
        conn.close()
    embed_cache._live_keys_reset(world)                              # 生きている鍵が 1 件も無い＝キャッシュごと消す
    embed_cache._prune_embed_cache(world)
    assert not p.exists()


def test_deferred_index_preserves_mapping_without_embedding_or_pruning(monkeypatch, tmp_path):
    from sherpa import embedding_choice
    from sherpa.es import missing_vectors

    bulk = _embed3_world(monkeypatch, tmp_path, n_docs=2, flush_chunks=1)
    seen = {}
    monkeypatch.setattr(indices, "ensure_index", lambda w, dim=None, emeta=None: seen.update(emeta) or True)
    monkeypatch.setattr(embeddings, "embed", lambda *a, **kw: pytest.fail("延期中に埋め込みを要求した"))
    monkeypatch.setattr(embed_cache, "_prune_embed_cache", lambda *a, **kw: pytest.fail("キャッシュを剪定した"))
    monkeypatch.setattr(indices, "query_count", lambda *a: 2)
    with embedding_choice.selected("defer"):
        result = build.index_world("w", row=offline_row("w"))
        assert result.get("error") is None
        assert seen["dim"] == 3
        assert result["vectors_missing"] == 2
        assert [doc["vector_status"] for doc in bulk.bodies] == ["missing", "missing"]
        assert missing_vectors.fill_missing_vectors("w", ingest_no=1)["missing"] == 2
        assert embed_fill._embed_fill("w", ["test"], _EC) == ([None], 0, 0)
    assert not embedding_choice.deferred()


def test_deferred_index_stops_before_build_if_ollama_dimension_unknown(monkeypatch, tmp_path):
    from sherpa import embedding_choice, es_publish

    bulk = _embed3_world(monkeypatch, tmp_path, n_docs=2, flush_chunks=1)
    monkeypatch.setattr(embeddings, "cfg", lambda *a, **kw: {"provider": "ollama", "model": "sample", "dim": None})
    monkeypatch.setattr(es_publish, "index_has_vectors", lambda w: False)
    with embedding_choice.selected("defer"):
        result = build.index_world("w", row=offline_row("w"))
    assert result["error"] == "embedding_dim_unknown"
    assert not bulk.bodies
