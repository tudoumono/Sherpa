"""LLM 成形の後の載せ直し（`rag_rewrite._reindex_after_rag_rewrite`）が、書き換えた文書が分かっていて言及の控えが使えるときだけ、
グラフを文書単位で差し替えることの試験（ほかは全体を組み直す）。外部の境界（DB・ES・Neo4j）は手元の偽物。名前は架空。
"""
from __future__ import annotations

import contextlib
from pathlib import Path

import pytest
from tests._replace_row import offline_row

from sherpa import documents, store, worlds
from sherpa.ingest import graph_doc_mentions, resolve_settings
from sherpa.ingest.derived import sigs
from sherpa.ingest.runs import es_step, graph_reflect, rag_rewrite

W = "rewrite_graph"


@pytest.fixture
def calls(monkeypatch, tmp_path):
    out: dict = {"per_doc": [], "full": 0, "usable": None, "missing": set(), "error": None}
    monkeypatch.setattr(store, "get_world", lambda w: {"world_id": W, "last_sig": "sig"})
    monkeypatch.setattr(store, "world_lock", lambda w, **kw: contextlib.nullcontext())
    monkeypatch.setattr(worlds, "derived_md_dir", lambda w: tmp_path)
    monkeypatch.setattr(resolve_settings, "pending", lambda row: False)
    monkeypatch.setattr(sigs, "drop_rag_sig_marker", lambda dmd: True)
    monkeypatch.setattr(sigs, "write_rag_sig_marker", lambda dmd: None)
    monkeypatch.setattr(es_step, "index_world_with_human_md_holdback", lambda w, **kw: {"available": True})
    monkeypatch.setattr(graph_doc_mentions, "usable", lambda w: out["usable"])
    monkeypatch.setattr(documents, "resolve", lambda rel, w: None if rel in out["missing"] else Path("/架空") / rel)

    def _per_doc(world, docs, *, row):
        if out["error"] is not None:
            raise out["error"]
        out["per_doc"].append([rel for rel, _rp in docs])
        return 1, 1

    def _full(world, *, row, graph_out=None):
        out["full"] += 1
        return 1, 1
    monkeypatch.setattr(graph_reflect, "reflect_doc_mentions", _per_doc)
    monkeypatch.setattr(graph_reflect, "_reflect_graph_after_rag_rewrite", _full)
    return out


def test_rewritten_documents_are_swapped_one_by_one_when_the_index_is_usable(calls):
    assert rag_rewrite._reindex_after_rag_rewrite(W, row=offline_row(W), rels=["a/x.xlsx", "b/y.docx"])
    assert calls["per_doc"] == [["a/x.xlsx", "b/y.docx"]] and calls["full"] == 0


@pytest.mark.parametrize("why", ["no_rels", "unusable", "source_missing", "refused", "write_failed"])
def test_otherwise_the_whole_graph_is_rebuilt(calls, why):
    """書き換えた文書が分からない（規則版への一掃）・控えが使えない・原本を引けない文書がある・差し替えが断られた・
    Neo4j の書き込みに失敗した（メモリ不足を含む）ときは全体を組み直す（行を残して後の成形を止めない）。"""
    rels = None if why == "no_rels" else ["a/x.xlsx"]
    if why == "unusable":
        calls["usable"] = "index_missing"
    elif why == "source_missing":
        calls["missing"] = {"a/x.xlsx"}
    elif why == "refused":
        calls["error"] = graph_doc_mentions.IndexUnusable("graph_missing")
    elif why == "write_failed":
        calls["error"] = RuntimeError("Neo.TransientError.General.MemoryPoolOutOfMemoryError")

    assert rag_rewrite._reindex_after_rag_rewrite(W, row=offline_row(W), rels=rels)
    assert calls["per_doc"] == [] and calls["full"] == 1
