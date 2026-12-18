"""文書 1 件だけを列挙する道（ES の 1 文書の読み手・台帳の 1 行の直し）が、ファイルの分類のキャッシュのほかの行を消さないことの確かめ。

原本と派生の置き場は使い捨ての場所。目録の DB への書き込み（`doc_names.swap`）だけ差し替える。
"""
from __future__ import annotations

import os
import sqlite3
import time

from sherpa import corpus_docs, worlds
from sherpa.es import doc_replace
from sherpa.ingest import doc_names
from sherpa.ingest.runs import ledger_rows
from tests._replace_row import offline_row

N = 50


def _world(monkeypatch, tmp_path):
    """文書 50 件の資料フォルダを置き、資料フォルダ全体を 1 回列挙して分類のキャッシュを満たす。"""
    wd = tmp_path / "world"; wd.mkdir()
    derived = tmp_path / "derived"; (derived / "md").mkdir(parents=True)
    monkeypatch.setattr(worlds, "world_dir", lambda w: wd)
    monkeypatch.setattr(worlds, "derived_dir", lambda w: derived)
    monkeypatch.setattr(worlds, "derived_md_dir", lambda w: derived / "md")
    monkeypatch.setattr(worlds, "derived_rag_dir", lambda w: derived / "rag")
    monkeypatch.setattr(worlds, "archives_dir", lambda w: tmp_path / "archives")
    past = time.time() - 60
    for i in range(N):
        p = wd / f"doc{i:02d}.txt"
        p.write_text(f"架空の本文 {i}", encoding="utf-8")
        os.utime(p, (past, past))
    assert len(list(corpus_docs.iter_world_documents("w", root=wd))) == N
    assert _cached_rows(tmp_path) == N
    return wd


def _cached_rows(tmp_path) -> int:
    con = sqlite3.connect(tmp_path / "derived" / "search_cache" / "cache.sqlite3")
    try:
        return con.execute("SELECT count(*) FROM classify").fetchone()[0]
    finally:
        con.close()


def test_es_reader_of_one_document_at_a_time_keeps_the_classification_cache(monkeypatch, tmp_path):
    """50 件を 1 件ずつ ES の読み手で読んだ後も、分類のキャッシュは 50 行のまま。"""
    wd = _world(monkeypatch, tmp_path)
    for i in range(N):
        rel = f"doc{i:02d}.txt"
        reader, err = doc_replace._chunk_reader("w", doc_replace._DocPlan(rel, wd / rel), doc_replace._Plan())
        assert err is None and list(reader)
    assert _cached_rows(tmp_path) == N


def test_fixing_one_ledger_row_at_a_time_keeps_the_classification_cache(monkeypatch, tmp_path):
    """50 件の台帳の行を 1 件ずつ直した後も、分類のキャッシュは 50 行のまま。"""
    wd = _world(monkeypatch, tmp_path)
    swapped: list = []
    monkeypatch.setattr(doc_names, "swap", lambda world, rel, new, graph, *, row: swapped.append(new["name"]))
    for i in range(N):
        rel = f"doc{i:02d}.txt"
        ledger_rows._fix_ledger_row("w", wd, wd / rel, rel, "sig", [[], []], row=offline_row("w"))
    assert len(swapped) == N
    assert _cached_rows(tmp_path) == N
