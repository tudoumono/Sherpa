"""ベクトルの容量削減（`_source` からベクトルを外す・埋め込みの次元を設定で選ぶ）の単体テスト（実 ES 不要）。
外部境界 `_req`／`embeddings.embed` だけ差し替える。
"""
from __future__ import annotations

import json

import pytest

from sherpa import embeddings, worlds; from sherpa.es import base, indices, freshness, doc_chunks, doc_replace, embed_cache, embed_keep
from tests._replace_row import offline_row


def test_mapping_excludes_embedding_from_source_only_when_vectors_enabled():
    assert indices._mapping(512, "standard")["mappings"]["_source"] == {"excludes": ["embedding"]}
    assert "_source" not in indices._mapping(None, "standard")["mappings"]


def test_mapping_flushes_and_merges_often_only_when_vectors_enabled():
    with_vec = indices._mapping(512, "standard")["settings"]["index"]
    assert with_vec["translog.flush_threshold_size"] == "256mb"
    assert with_vec["merge.policy.segments_per_tier"] == with_vec["merge.policy.max_merge_at_once"] == 4
    assert indices._mapping(None, "standard")["settings"]["index"] == {"refresh_interval": "-1"}


@pytest.mark.parametrize("raw,model,expected", [
    (None, None, 1536), (None, "text-embedding-3-large", 1536), (None, "my-azure-deploy", 1536),
    (1024, None, 1024), (64, None, 64), (63, None, 1536), (4097, None, 1536),
    (2048, None, 1536), (2048, "text-embedding-3-large", 2048), (4096, "text-embedding-3-large", 3072),
    (True, None, 1536), ("512", None, 1536), (1.5, None, 1536),
])
def test_effective_embed_dim(raw, model, expected):
    settings = {} if raw is None else {"embed_dim": raw}
    assert embeddings.effective_embed_dim(settings, model) == expected


def test_embed_dim_changes_cfg_dim_cache_key_and_forces_reindex(monkeypatch):
    from sherpa import store
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    monkeypatch.setattr(store, "get_system_settings", lambda: {"personal_api_keys_allowed": True, "embed_dim": 512})
    ec512 = embeddings.cfg({"extract_provider": "openai", "openai_api_key": "sk-test"})
    monkeypatch.setattr(store, "get_system_settings", lambda: {"personal_api_keys_allowed": True})
    ec1536 = embeddings.cfg({"extract_provider": "openai", "openai_api_key": "sk-test"})
    assert (ec512["dim"], ec1536["dim"]) == (512, 1536)
    assert embed_cache._chunk_key(ec512, "本文") != embed_cache._chunk_key(ec1536, "本文")  # 違う次元のキャッシュは使い回さない

    monkeypatch.setattr(base, "available", lambda: True)
    monkeypatch.setattr(indices, "_index_kind", lambda w: "alias")
    monkeypatch.setattr(indices, "count", lambda w: 5)
    monkeypatch.setattr(freshness, "_arms_config_sig", lambda: "sig-A")
    monkeypatch.setattr(freshness, "_human_md_config_sig", lambda world: None)
    monkeypatch.setattr(freshness, "_analyzer_config_sig", lambda: "acfg-A")
    monkeypatch.setattr(doc_chunks, "_CHUNK_LINES", 40)
    meta = {"content_sig": "c1", "mapping_version": freshness.ES_MAPPING_VERSION, "arms_sig": "sig-A",
            "analyzer_config_sig": "acfg-A", "source_excluded": True, "embed_provider": "openai",
            "embed_model": ec1536["model"], "dim": 1536, "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID, "quant": embeddings.ES_VECTOR_QUANT}
    monkeypatch.setattr(indices, "_index_meta", lambda w: meta)
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: ec1536)
    assert freshness.needs_reindex("w", "c1") is False
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: ec512)
    assert freshness.needs_reindex("w", "c1") is True


def test_replace_document_failure_discards_the_clone_and_sends_nothing_to_the_live_index(monkeypatch, tmp_path):
    """途中の送信が失敗したら複製を捨てる。公開中の索引へは何も送らず、古い断片の埋め込みを取り直さない（API は新しい断片の分だけ）。"""
    import urllib.error

    from _es_doc_fake import CONTENT_SIG, DocEs, chunk, patch_env
    ec = {"provider": "openai", "model": "m", "dim": 3}
    monkeypatch.setattr(worlds, "semantic_dir", lambda w: tmp_path / w / "semantic")
    es = DocEs(docs={"a.md#1": {"doc_id": "a.md", "text": "古い1"}, "a.md#2": {"doc_id": "a.md", "text": "古い2"}})
    es.indices[es.first]["meta"].update({"embed_provider": "openai", "embed_model": "m", "dim": 3,
                                         "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID, "quant": embeddings.ES_VECTOR_QUANT})
    es.fail.append(("POST", "/_bulk", urllib.error.URLError("down")))
    patch_env(monkeypatch, tmp_path, es, [chunk("a.md", 3, "新しい")], ec=ec)
    asked: list = []
    monkeypatch.setattr(embeddings, "embed", lambda texts, ec_, **kw: asked.append(list(texts)) or [[1.0, 0.0, 0.0]] * len(texts))
    r = doc_replace.replace_documents("w", [("a.md", tmp_path / "a.md")], content_sig=CONTENT_SIG, row=offline_row("w"))
    assert r == {"available": True, "error": "bulk_failed"} and asked == [[*embed_keep.REF_TEXTS, "新しい"]]   # 空のキャッシュは最初の送信で宛先の印を作る
    assert list(es.indices) == [es.first] and es.visible("a.md") == {"a.md#1", "a.md#2"}
    assert es.first not in es.bulk_to and es.indices[es.first]["block"] is False


def test_validate_embed_dim_accepts_only_range():
    from fastapi import HTTPException
    from sherpa.routers import embed_tuning as se
    assert se._validate_dim(None) is None
    assert se._validate_dim(64) == 64 and se._validate_dim(4096) == 4096
    for bad in (0, 63, 4097):
        with pytest.raises(HTTPException) as ei:
            se._validate_dim(bad)
        assert ei.value.status_code == 422
