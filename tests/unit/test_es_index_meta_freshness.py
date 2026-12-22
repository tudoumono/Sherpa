"""索引の署名・再索引判定。"""
from __future__ import annotations

import json

import pytest
from _es_index_meta import _index_env, _path_rules_without_db

from sherpa import embeddings
from sherpa.es import base as es_base
from sherpa.es import build, indices
from sherpa.es import doc_chunks as es_doc_chunks
from sherpa.es import freshness as es_freshness
from sherpa.ingest.analyzers import registry
from tests._replace_row import offline_row

# ---- _meta の記録と再索引判定（needs_reindex） ----

@pytest.mark.parametrize("chunk_lines,expected", [(40, None), (80, 80)])
def test_index_world_records_signatures_in_meta(monkeypatch, chunk_lines, expected):
    _index_env(monkeypatch)
    monkeypatch.setattr(es_freshness, "_arms_config_sig", lambda: "sig-xyz")
    monkeypatch.setattr(es_freshness, "_analyzer_config_sig", lambda: "acfg-xyz")
    monkeypatch.setattr(es_doc_chunks, "_CHUNK_LINES", chunk_lines)
    captured = {}

    def fake_ensure_index(w, dim=None, emeta=None):
        captured.update(emeta or {})
        return True

    monkeypatch.setattr(indices, "ensure_index", fake_ensure_index)
    build.index_world("w", row=offline_row("w"))
    assert captured["mapping_version"] == es_freshness.ES_MAPPING_VERSION
    assert captured["arms_sig"] == "sig-xyz" and captured["analyzer_config_sig"] == "acfg-xyz"
    assert captured.get("chunk_lines") == expected                # 既定粒度は書かない


def _reindex_env(monkeypatch):
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(indices, "_index_kind", lambda w: "alias")
    monkeypatch.setattr(indices, "count", lambda w: 5)
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: None)
    monkeypatch.setattr(es_freshness, "_arms_config_sig", lambda: "sig-A")
    monkeypatch.setattr(es_freshness, "_human_md_config_sig", lambda world: "current")
    monkeypatch.setattr(es_freshness, "_analyzer_config_sig", lambda: "acfg-A")
    monkeypatch.setattr(es_doc_chunks, "_CHUNK_LINES", 40)


def _full_meta(**over) -> dict:
    meta = {"content_sig": "c1", "mapping_version": es_freshness.ES_MAPPING_VERSION,
            "arms_sig": "sig-A", "analyzer_config_sig": "acfg-A", "human_md_sig": "current", "source_excluded": True}
    meta.update(over)
    return {k: v for k, v in meta.items() if v is not _DROP}


_DROP = object()


@pytest.mark.parametrize("meta_over,patches,expected", [
    ({}, {}, False),
    ({}, {"_analyzer_config_sig": lambda: "acfg-B"}, True),
    ({"analyzer_config_sig": _DROP}, {}, True),
    ({}, {"_arms_config_sig": lambda: "sig-B"}, True),
    ({"arms_sig": _DROP, "mapping_version": _DROP, "analyzer_config_sig": _DROP}, {}, True),
    ({"mapping_version": "1"}, {}, True),
    ({"mapping_version": "2"}, {}, True),
    ({"mapping_version": "3"}, {}, True),
    ({"mapping_version": "5"}, {}, True),
    ({"mapping_version": "6"}, {}, True),
    ({"mapping_version": "7"}, {}, True),
    ({"source_excluded": _DROP}, {}, True),     # ソースのチャンクが残っている旧索引（印なし）
    ({"chunk_lines": 40}, {}, False),
    ({"chunk_lines": 40}, {"_CHUNK_LINES": 80}, True),
    ({}, {"_CHUNK_LINES": 80}, True),          # chunk_lines 欠落は旧既定 40 として扱う
])
def test_needs_reindex_reacts_to_each_dimension(monkeypatch, meta_over, patches, expected):
    _reindex_env(monkeypatch)
    for name, value in patches.items():
        monkeypatch.setattr(es_doc_chunks if name == "_CHUNK_LINES" else es_freshness, name, value)
    monkeypatch.setattr(indices, "_index_meta", lambda w: _full_meta(**meta_over))
    assert es_freshness.needs_reindex("w", "c1") is expected


def test_needs_reindex_reacts_to_embed_algo_drift(monkeypatch):
    _reindex_env(monkeypatch)
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: {
        "provider": "openai", "model": "m", "dim": 3})
    base = _full_meta(embed_provider="openai", embed_model="m", dim=3, quant=embeddings.ES_VECTOR_QUANT)
    for algo, expected in ((_DROP, True), (embeddings.EMBEDDING_INPUT_ALGORITHM_ID, False),
                           ("old-algo-v0", True)):
        meta = dict(base) if algo is _DROP else dict(base, embed_algo=algo)
        monkeypatch.setattr(indices, "_index_meta", lambda w, m=meta: dict(m))
        assert es_freshness.needs_reindex("w", "c1") is expected


def test_needs_reindex_reacts_to_human_md_drift_regardless_of_rag_es_setting(monkeypatch):
    from sherpa.ingest.derived import sigs
    # `_human_md_config_sig` は実関数を使うので `_reindex_env` は使わない
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(indices, "_index_kind", lambda w: "alias")
    monkeypatch.setattr(indices, "count", lambda w: 5)
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: None)
    monkeypatch.setattr(es_freshness, "_arms_config_sig", lambda: "sig-A")
    monkeypatch.setattr(es_freshness, "_analyzer_config_sig", lambda: None)
    monkeypatch.setattr(sigs, "_current_human_md_sig", lambda: "human-md-vNEW")

    def meta_with(sig):
        return lambda w: {"content_sig": "c1", "mapping_version": es_freshness.ES_MAPPING_VERSION,
                          "arms_sig": "sig-A", "human_md_sig": sig, "source_excluded": True}

    monkeypatch.setattr(indices, "_index_meta", meta_with("human-md-vOLD"))
    assert es_freshness.needs_reindex("w", "c1") is True
    assert es_freshness.needs_reindex("w", "c1") is True
    monkeypatch.setattr(indices, "_index_meta", meta_with("human-md-vNEW"))
    assert es_freshness.needs_reindex("w", "c1") is False


def test_analyzer_config_sig_survives_json_round_trip():
    raw_tuple = registry.config_signature()
    assert json.loads(json.dumps(raw_tuple)) != raw_tuple        # 対照: 生のタプルは JSON 往復で型が変わる
    sig = es_freshness._analyzer_config_sig()
    assert isinstance(sig, str)
    assert json.loads(json.dumps(sig)) == sig == es_freshness._analyzer_config_sig()


def test_stale_mapping_v4_index_triggers_reindex_once_then_stays_stable(monkeypatch):
    _index_env(monkeypatch)
    monkeypatch.setattr(indices, "_index_kind", lambda w: "alias")
    monkeypatch.setattr(indices, "count", lambda w: 5)
    monkeypatch.setattr(es_freshness, "_arms_config_sig", lambda: "sig-A")
    store = {"content_sig": "c1", "mapping_version": "4", "arms_sig": "sig-A"}
    monkeypatch.setattr(indices, "_index_meta", lambda w: dict(store))
    monkeypatch.setattr(es_freshness, "_confirm_content_sig",
                        lambda w, sig, idx=None, **kw: store.__setitem__("content_sig", sig) if sig else None)
    ensure_calls = {"n": 0}

    def fake_ensure_index(w, dim=None, emeta=None):
        ensure_calls["n"] += 1
        store.clear()
        store.update(emeta or {})
        return True

    monkeypatch.setattr(indices, "ensure_index", fake_ensure_index)
    assert es_freshness.needs_reindex("w", "c1") is True
    build.index_world("w", content_sig="c1", row=offline_row("w"))
    assert ensure_calls["n"] == 1
    assert es_freshness.needs_reindex("w", "c1") is False


# ---- _arms_config_sig / _human_md_config_sig / confirm_human_md_meta ----

def test_arms_config_sig_failsafe_on_error(monkeypatch):
    from sherpa.ingest.derived import arms_state

    def _boom():
        raise RuntimeError("構成読み取り失敗")

    monkeypatch.setattr(arms_state, "_current_arms_sig", _boom)
    assert es_freshness._arms_config_sig() is None


def _human_md_world(monkeypatch, tmp_path, *, render_drift, es_drift):
    from sherpa import worlds as worlds_mod
    from sherpa.ingest.derived import human_refresh, sigs
    wd = tmp_path / "world"
    wd.mkdir(exist_ok=True)
    dmd = tmp_path / "derived"
    dmd.mkdir(exist_ok=True)
    monkeypatch.setattr(worlds_mod, "world_dir", lambda w: wd)
    monkeypatch.setattr(worlds_mod, "derived_md_dir", lambda w: dmd)
    monkeypatch.setattr(sigs, "_current_human_md_sig", lambda: "human-md-vX")
    monkeypatch.setattr(human_refresh, "human_md_sig_drift", lambda wd_, dmd_, world=None: render_drift)
    monkeypatch.setattr(sigs, "human_md_es_sig_drift", lambda dmd_: es_drift)


def test_human_md_config_sig_value_and_failsafe(monkeypatch):
    from sherpa.ingest.derived import sigs
    monkeypatch.setattr(sigs, "_current_human_md_sig", lambda: "human-md-vX")
    assert es_freshness._human_md_config_sig("w") == "human-md-vX"          # 未登録 world は pending 評価の対象外
    assert es_freshness._human_md_config_sig("w") == "human-md-vX"

    def _boom():
        raise RuntimeError("構成読み取り失敗")

    monkeypatch.setattr(sigs, "_current_human_md_sig", _boom)
    assert es_freshness._human_md_config_sig("w") is None


def test_human_md_config_sig_fail_closed_while_world_has_pending_human_md_drift(monkeypatch, tmp_path):
    from sherpa.ingest.derived import human_refresh, sigs
    _human_md_world(monkeypatch, tmp_path, render_drift=True, es_drift=True)
    assert es_freshness._human_md_config_sig("w") == es_freshness._HUMAN_MD_PENDING_SENTINEL
    monkeypatch.setattr(human_refresh, "human_md_sig_drift", lambda wd, dmd, world=None: False)
    assert es_freshness._human_md_config_sig("w") == es_freshness._HUMAN_MD_PENDING_SENTINEL   # ES 側マーカーが残る間
    monkeypatch.setattr(sigs, "human_md_es_sig_drift", lambda dmd: False)
    assert es_freshness._human_md_config_sig("w") == "human-md-vX"


def test_confirm_human_md_meta_updates_field_and_converges_needs_reindex(monkeypatch, tmp_path):
    _human_md_world(monkeypatch, tmp_path, render_drift=False, es_drift=False)
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(indices, "_index_kind", lambda w: "alias")
    monkeypatch.setattr(indices, "count", lambda w: 5)
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: None)
    monkeypatch.setattr(es_freshness, "_arms_config_sig", lambda: "sig-A")
    monkeypatch.setattr(es_freshness, "_analyzer_config_sig", lambda: "acfg-A")
    meta = _full_meta(human_md_sig=None, world_id="w")
    monkeypatch.setattr(indices, "_index_meta", lambda w: dict(meta))
    assert es_freshness.needs_reindex("w", "c1") is True             # human_md_sig=None ≠ 現行（収束前）

    put_calls: list[tuple] = []

    def _fake_req(method, path, body=None, **kw):
        if method == "PUT" and path.endswith("/_mapping"):
            put_calls.append((path, body))
            meta.update(body["_meta"])
        return {}

    monkeypatch.setattr(es_base, "_req", _fake_req)
    assert es_freshness.confirm_human_md_meta("w") is True
    assert len(put_calls) == 1
    assert put_calls[0][1]["_meta"]["human_md_sig"] == "human-md-vX"
    assert put_calls[0][1]["_meta"]["content_sig"] == "c1"       # 既存フィールドは保持
    assert es_freshness.needs_reindex("w", "c1") is False


@pytest.mark.parametrize("render_drift,index_meta", [(True, {}), (False, None)], ids=["still_pending", "meta_get_failed"])
def test_confirm_human_md_meta_does_not_put(monkeypatch, tmp_path, render_drift, index_meta):
    """pending の間、および `_meta` の GET 失敗（None・Put Mapping は `_meta` を丸ごと置換するため
    `{}` 扱いで PUT すると既存フィールドを消す）の間は PUT しない。"""
    _human_md_world(monkeypatch, tmp_path, render_drift=render_drift, es_drift=False)
    monkeypatch.setattr(indices, "_index_meta", lambda w: index_meta)
    put_calls: list[tuple] = []
    monkeypatch.setattr(es_base, "_req", lambda *a, **kw: put_calls.append(a) or {})
    assert es_freshness.confirm_human_md_meta("w") is False
    assert put_calls == []


def test_confirm_content_sig_skips_put_when_meta_get_fails(monkeypatch):
    monkeypatch.setattr(indices, "count", lambda w: 5)
    monkeypatch.setattr(indices, "_index_meta", lambda w: None)
    put_calls: list[tuple] = []
    monkeypatch.setattr(es_base, "_req", lambda *a, **kw: put_calls.append(a) or {})
    es_freshness._confirm_content_sig("w", "sig-A", row=offline_row("w"))
    assert put_calls == []


def test_source_only_world_converges_after_one_rebuild(monkeypatch):
    """ソースだけの資料フォルダは正当に 0 件。張り直して件数 0 を刻んだあとは、毎回は張り直さない。"""
    _reindex_env(monkeypatch)
    monkeypatch.setattr(indices, "count", lambda w: 0)
    monkeypatch.setattr(indices, "_index_meta", lambda w: _full_meta(doc_count=0))
    assert es_freshness.needs_reindex("w", "c1") is False
    monkeypatch.setattr(indices, "_index_meta", lambda w: _full_meta())               # 件数の印なし＝未確定の空
    assert es_freshness.needs_reindex("w", "c1") is True
    monkeypatch.setattr(indices, "_index_meta", lambda w: _full_meta(doc_count=7))    # 件数の印があるのに空＝欠けた
    assert es_freshness.needs_reindex("w", "c1") is True
