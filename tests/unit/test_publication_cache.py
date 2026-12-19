"""検索データを作り直すときの SQLite の分離とベクトルの再利用。"""
from __future__ import annotations

import pytest

from sherpa.es import embed_cache
from sherpa.publication import binding, cache, state


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path))
    settings = {"provider": "ollama", "target": "local", "model": "sample", "dimensions": 2}
    source = {"slot": "A", "id": "one", "settings": settings, "legacy_cache": True, "status": "ready"}
    target = {"slot": "B", "id": "two", "settings": dict(settings), "status": "building"}
    data = {"live": source, "standby": target}
    monkeypatch.setattr(state, "read", lambda world: data)
    return data


def _key(text="article"):
    return embed_cache._chunk_key({"provider": "ollama", "model": "sample", "dim": 2}, text)


def test_copy_only_requested_vectors_before_removing_the_source(pair):
    old = _key()
    with binding.select("test", pair["live"]):
        assert _key() == old
        embed_cache._embed_cache_write_batch("test", {old: [1., 0.], _key("extra"): [0., 1.]})
        source = embed_cache._embed_cache_db_path("test")
    with binding.select("test", pair["standby"]):
        assert embed_cache._embed_cache_db_path("test") != source
        key = _key()
        assert key != old
        assert embed_cache._embed_cache_lookup_batch("test", [key], 2)[key].tolist() == [127, 0]
        assert cache.shared_bytes("test", pair) == 2
    with binding.select("test", pair["live"]):
        assert embed_cache._embed_cache_lookup_batch("test", [_key("extra")], 2)
        embed_cache._delete_embed_cache("test")
    with binding.select("test", pair["standby"]):
        assert embed_cache._embed_cache_lookup_batch("test", [key], 2)[key].tolist() == [127, 0]
        assert not embed_cache._embed_cache_lookup_batch("test", [_key("extra")], 2)


def test_new_destination_skips_both_old_caches(pair):
    for slot in pair.values():
        with binding.select("test", slot):
            embed_cache._embed_cache_write_batch("test", {_key(): [1., 0.]})
    pair["standby"]["settings"]["target"] = "changed"
    with binding.select("test", pair["standby"]):
        assert not embed_cache._embed_cache_lookup_batch("test", [_key()], 2)
    assert cache.shared_bytes("test", pair) == 0
