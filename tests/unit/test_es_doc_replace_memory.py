"""`es.doc_replace.replace_documents` が、まとめて入れ替える文書の数によらず、本文を同時に 1 文書分ほどしか持たないことの確かめ。

原本は使い捨ての資料フォルダに置き、文書の列挙と断片の組み立ては本物を通す。外部境界 `es.base._req` だけ、
本文を持たない偽の ES へ差し替える（偽の側が本文をためると、測る値に混ざるため）。
"""
from __future__ import annotations

import gc
import multiprocessing
import shutil
import tracemalloc
from concurrent.futures import ProcessPoolExecutor

import pytest

from sherpa import embeddings, worlds
from sherpa.es import base, doc_replace as es_doc_replace
from tests._replace_row import offline_row
from _es_doc_fake import CONTENT_SIG, DocEs

DOC_BYTES = 512 * 1024
_LINE = "x" * 2047 + "\n"


class _BodylessEs(DocEs):
    """受けた断片の本文を捨て、ID と文書の名前だけを持つ偽の ES。受けた要求の中身も残さない。"""

    def req(self, method, path, body=None, ndjson=False, timeout=None):
        res = super().req(method, path, body, ndjson=ndjson, timeout=timeout)
        self.log[-1] = (method, path, None)
        return res

    def _bulk(self, name, idx, text):
        res = super()._bulk(name, idx, text)
        for i, b in idx["docs"].items():
            idx["docs"][i] = {"doc_id": b.get("doc_id")}
        return res


def _peak_bytes(monkeypatch, tmp_path, n: int) -> int:
    wd = tmp_path / f"world{n}"; wd.mkdir()
    monkeypatch.setattr(worlds, "world_dir", lambda w: wd)
    monkeypatch.setattr(worlds, "derived_dir", lambda w: tmp_path / f"derived{n}")
    monkeypatch.setattr(worlds, "derived_md_dir", lambda w: tmp_path / f"derived{n}" / "md")
    monkeypatch.setattr(worlds, "derived_rag_dir", lambda w: tmp_path / f"derived{n}" / "rag")
    monkeypatch.setattr(worlds, "archives_dir", lambda w: tmp_path / f"archives{n}")
    docs = []
    for i in range(n):
        p = wd / f"doc{i:02d}.txt"
        p.write_text(_LINE * (DOC_BYTES // len(_LINE)), encoding="ascii")
        docs.append((p.name, p))
    es = _BodylessEs(docs={"other.txt#1": {"doc_id": "other.txt"}})
    monkeypatch.setattr(base, "_req", es.req)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: type("U", (), {"free": 1024 ** 4})())
    monkeypatch.setattr(base, "available", lambda: True)
    monkeypatch.setattr(base, "_embed_system_settings_snapshot", lambda: {})
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: None)
    gc.collect()
    tracemalloc.start()
    try:
        r = es_doc_replace.replace_documents("w", docs, content_sig=CONTENT_SIG, row=offline_row("w"))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert "error" not in r and r["doc_count"] == 1 + sum(len(es.visible(rel)) for rel, _p in docs)
    return peak


def _measure_peaks(tmp_path):
    with pytest.MonkeyPatch.context() as patch:
        _peak_bytes(patch, tmp_path, 2)
        return {n: _peak_bytes(patch, tmp_path, n) for n in (1, 10, 50)}


@pytest.mark.slow
def test_replacing_many_documents_holds_about_one_document_of_text_at_a_time(tmp_path):
    """1・10・50 件のどれでもピークは 1 文書の 8 倍（読んでいる 1 文書と、送り手が持ち越す・送っている途中の断片）に収まり、
    10 件から 50 件に増やしても 1 文書分も増えない（遅く読み込むモジュールは先に 2 件で 1 回流して読み込んでおく）。"""
    # tracemalloc は同じプロセスの全スレッドを測るため、新しいプロセスで測定する。
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
        peaks = pool.submit(_measure_peaks, tmp_path).result()
    assert max(peaks.values()) < 8 * DOC_BYTES, peaks
    assert peaks[50] - peaks[10] < DOC_BYTES, peaks
