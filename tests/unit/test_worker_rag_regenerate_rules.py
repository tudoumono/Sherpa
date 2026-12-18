"""L5・§8.6-2「規則版で再生成」と、LLM 成形反映後の ES 再索引配線を pin する
（`runs.rag_rewrite.regenerate_rag_rule_only`／`runs.rag_rewrite._reindex_after_rag_rewrite`／`runs.rag_rewrite.llm_render_pass`）。

すべて monkeypatch のみ（実 DB/ES/LLM 呼び出しは発生しない）。
"""
from __future__ import annotations

import contextlib

from sherpa import store, worlds
from sherpa.ingest import llm_render; from sherpa.ingest.runs import rag_rewrite, graph_reflect, es_step; from sherpa.ingest.derived import refresh, sigs
from tests._replace_row import use_offline_rows, offline_row
import pytest


@pytest.fixture(autouse=True)
def _offline_rows(monkeypatch):
    use_offline_rows(monkeypatch)


@contextlib.contextmanager
def _noop_lock(world_id, **kw):
    yield


# ---- regenerate_rag_rule_only ----------------------------------------------------------------

def test_regenerate_rag_rule_only_unavailable_when_world_dir_missing(monkeypatch):
    monkeypatch.setattr(worlds, "world_dir", lambda world: None)
    result = rag_rewrite.regenerate_rag_rule_only("v1", run_id=1)
    assert result == {"status": "unavailable"}


def test_regenerate_rag_rule_only_success_path(monkeypatch, tmp_path):
    dmd = tmp_path / "derived" / "md"
    dmd.mkdir(parents=True)
    monkeypatch.setattr(worlds, "world_dir", lambda world: tmp_path / "world")
    monkeypatch.setattr(worlds, "derived_md_dir", lambda world: dmd)
    monkeypatch.setattr(store, "world_lock", _noop_lock)

    cleared = []
    monkeypatch.setattr(llm_render, "clear_cache", lambda world: cleared.append(world))

    refresh_calls = []

    def _fake_refresh_rag(wd, derived, *, row, write_rag_sig_marker=True, world=None):
        refresh_calls.append(write_rag_sig_marker)
        return {"rag_generated": 3, "rag_failed": 0, "rag_failures": []}
    monkeypatch.setattr(refresh, "refresh_rag", _fake_refresh_rag)

    reindex_calls = []
    monkeypatch.setattr(rag_rewrite, "_reindex_after_rag_rewrite", lambda world, *, row: reindex_calls.append(world) or True)

    result = rag_rewrite.regenerate_rag_rule_only("v1", run_id=1)
    assert cleared == ["v1"]
    assert refresh_calls == [False]          # RAG_ES有効＝マーカー保留（_reindex_after_rag_rewriteが確定）
    assert reindex_calls == ["v1"]
    assert result["status"] == "ok"
    assert result["rag_generated"] == 3


def test_regenerate_rag_rule_only_defers_marker(monkeypatch, tmp_path):
    dmd = tmp_path / "derived" / "md"
    dmd.mkdir(parents=True)
    monkeypatch.setattr(worlds, "world_dir", lambda world: tmp_path / "world")
    monkeypatch.setattr(worlds, "derived_md_dir", lambda world: dmd)
    monkeypatch.setattr(store, "world_lock", _noop_lock)
    monkeypatch.setattr(llm_render, "clear_cache", lambda world: None)

    refresh_calls = []

    def _fake_refresh_rag(wd, derived, *, row, write_rag_sig_marker=True, world=None):
        refresh_calls.append(write_rag_sig_marker)
        return {"rag_generated": 1, "rag_failed": 0, "rag_failures": []}
    monkeypatch.setattr(refresh, "refresh_rag", _fake_refresh_rag)
    monkeypatch.setattr(rag_rewrite, "_reindex_after_rag_rewrite", lambda world, *, row: True)

    rag_rewrite.regenerate_rag_rule_only("v1", run_id=1)
    assert refresh_calls == [False]          # RAG_ES有効＝マーカー保留（_reindex_after_rag_rewriteが確定）


def test_regenerate_rag_rule_only_partial_failure(monkeypatch, tmp_path):
    dmd = tmp_path / "derived" / "md"
    dmd.mkdir(parents=True)
    monkeypatch.setattr(worlds, "world_dir", lambda world: tmp_path / "world")
    monkeypatch.setattr(worlds, "derived_md_dir", lambda world: dmd)
    monkeypatch.setattr(store, "world_lock", _noop_lock)
    monkeypatch.setattr(llm_render, "clear_cache", lambda world: None)
    monkeypatch.setattr(refresh, "refresh_rag",
                        lambda wd, derived, **kw: {"rag_generated": 1, "rag_failed": 1,
                                                    "rag_failures": [{"doc": "a", "reason": "x"}]})
    result = rag_rewrite.regenerate_rag_rule_only("v1", run_id=1)
    assert result["status"] == "partial_failure"


def test_regenerate_rag_rule_only_es_reindex_failed(monkeypatch, tmp_path):
    dmd = tmp_path / "derived" / "md"
    dmd.mkdir(parents=True)
    monkeypatch.setattr(worlds, "world_dir", lambda world: tmp_path / "world")
    monkeypatch.setattr(worlds, "derived_md_dir", lambda world: dmd)
    monkeypatch.setattr(store, "world_lock", _noop_lock)
    monkeypatch.setattr(llm_render, "clear_cache", lambda world: None)
    monkeypatch.setattr(refresh, "refresh_rag",
                        lambda wd, derived, **kw: {"rag_generated": 1, "rag_failed": 0, "rag_failures": []})
    monkeypatch.setattr(rag_rewrite, "_reindex_after_rag_rewrite", lambda world, *, row: False)
    result = rag_rewrite.regenerate_rag_rule_only("v1", run_id=1)
    assert result["status"] == "es_reindex_failed"


# ---- _reindex_after_rag_rewrite ----------------------------------------------------------------

def test_reindex_after_rag_rewrite_returns_false_when_sig_missing(monkeypatch):
    monkeypatch.setattr(store, "get_world", lambda world: {"last_sig": ""})
    assert rag_rewrite._reindex_after_rag_rewrite("v1", row=offline_row("v1")) is False


def test_reindex_after_rag_rewrite_marker_drop_failure(monkeypatch):
    monkeypatch.setattr(store, "get_world", lambda world: {"last_sig": "sig"})
    monkeypatch.setattr(store, "world_lock", _noop_lock)
    monkeypatch.setattr(worlds, "derived_md_dir", lambda world: "dmd")
    monkeypatch.setattr(graph_reflect, "_reflect_graph_after_rag_rewrite", lambda world, **_kw: None)
    monkeypatch.setattr(sigs, "drop_rag_sig_marker", lambda dmd: False)

    def _boom(*a, **kw):
        raise AssertionError("マーカー無効化に失敗したら索引を開始してはいけない")
    monkeypatch.setattr(es_step, "index_world_with_human_md_holdback", _boom)
    assert rag_rewrite._reindex_after_rag_rewrite("v1", row=offline_row("v1")) is False


def test_reindex_after_rag_rewrite_success_writes_marker(monkeypatch):
    monkeypatch.setattr(store, "get_world", lambda world: {"last_sig": "sig"})
    monkeypatch.setattr(store, "world_lock", _noop_lock)
    monkeypatch.setattr(worlds, "derived_md_dir", lambda world: "dmd")
    monkeypatch.setattr(graph_reflect, "_reflect_graph_after_rag_rewrite", lambda world, **_kw: None)
    monkeypatch.setattr(sigs, "drop_rag_sig_marker", lambda dmd: True)
    monkeypatch.setattr(es_step, "index_world_with_human_md_holdback",
                        lambda world, content_sig=None, **kw: {"available": True})
    written = []
    monkeypatch.setattr(sigs, "write_rag_sig_marker", lambda dmd: written.append(dmd))
    assert rag_rewrite._reindex_after_rag_rewrite("v1", row=offline_row("v1")) is True
    assert written == ["dmd"]


def test_reindex_after_rag_rewrite_es_failure_does_not_write_marker(monkeypatch):
    monkeypatch.setattr(store, "get_world", lambda world: {"last_sig": "sig"})
    monkeypatch.setattr(store, "world_lock", _noop_lock)
    monkeypatch.setattr(worlds, "derived_md_dir", lambda world: "dmd")
    monkeypatch.setattr(graph_reflect, "_reflect_graph_after_rag_rewrite", lambda world, **_kw: None)
    monkeypatch.setattr(sigs, "drop_rag_sig_marker", lambda dmd: True)
    monkeypatch.setattr(es_step, "index_world_with_human_md_holdback",
                        lambda world, content_sig=None, **kw: {"available": False, "error": "unreachable"})

    def _boom(dmd):
        raise AssertionError("ES失敗時にマーカーを確定してはいけない")
    monkeypatch.setattr(sigs, "write_rag_sig_marker", _boom)
    assert rag_rewrite._reindex_after_rag_rewrite("v1", row=offline_row("v1")) is False


# ---- llm_render_pass ----------------------------------------------------------------------

def test_llm_render_pass_triggers_reindex_only_when_something_changed(monkeypatch):
    class _Result:
        changed_rels = ["a.xlsx"]
    monkeypatch.setattr(llm_render, "prepare", lambda world, settings=None: {"provider": "p", "model": "m"})
    monkeypatch.setattr(llm_render, "run_world_pass", lambda world, **kw: _Result())
    calls = []
    monkeypatch.setattr(rag_rewrite, "_reindex_after_rag_rewrite", lambda world, *, row, rels=None: calls.append((world, rels)))
    rag_rewrite.llm_render_pass("v1")
    assert calls == [("v1", ["a.xlsx"])]


def test_llm_render_pass_skips_reindex_when_nothing_changed(monkeypatch):
    class _Result:
        changed_rels = []
    monkeypatch.setattr(llm_render, "prepare", lambda world, settings=None: {"provider": "p", "model": "m"})
    monkeypatch.setattr(llm_render, "run_world_pass", lambda world, **kw: _Result())
    calls = []
    monkeypatch.setattr(rag_rewrite, "_reindex_after_rag_rewrite", lambda world, *, row: calls.append(world))
    rag_rewrite.llm_render_pass("v1")
    assert calls == []


def test_reflect_graph_after_rag_rewrite_refuses_blocked_graph(monkeypatch):
    """軽量再生成後のグラフ追随は、blocked flag（不可読/途中で変わったコード）があるとき
    部分グラフで既存グラフを置換しない（例外で呼び出し元へ・次回 sync の全再構築に委ねる）。"""
    import pytest
    from sherpa.ingest import world_neo4j; from sherpa.ingest.runs import graph_reflect
    monkeypatch.setattr(graph_reflect, "build_world_graph",
                        lambda world: ([], [], [{"doc": "a.cbl", "reason": "changed_between_passes", "action": "blocked"}]))
    loaded = []
    monkeypatch.setattr(world_neo4j, "_env", lambda: {"uri": "u", "user": "x", "pw": "y"})
    monkeypatch.setattr(world_neo4j, "load_world", lambda *a, **k: loaded.append(a))
    with pytest.raises(RuntimeError):
        graph_reflect._reflect_graph_after_rag_rewrite("w", row=offline_row("w"))
    assert loaded == []
