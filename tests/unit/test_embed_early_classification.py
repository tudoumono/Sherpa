"""MD 化と並行した埋め込みが、1 文書ごとに分類のキャッシュを開かずに、索引の段と同じ文書・同じ断片を選ぶことの確かめ。

原本と派生の置き場は使い捨ての場所。分類・列挙・断片の組み立ては本物を流す。
"""
from __future__ import annotations

import os
import time

import pytest

from sherpa import corpus_docs, search_cache, worlds
from sherpa.es import doc_chunks, embed_early, rag_chunks

W = "w"
pytestmark = pytest.mark.usefixtures("upstream_only_registry")

SOURCES = {
    "架空の表.xlsx": b"PK",
    "未変換.docx": b"PK",
    "設計.md": "# 架空の設計\n本文".encode(),
    "メモ.txt": "架空のメモ".encode("cp932"),
    "一覧.csv": "列1,列2\n1,2\n".encode(),
    "処理.py": b"print(1)\n",
    ".env": b"TOKEN=example",
    "判別不能.txt": bytes(range(128, 256)) * 40,
    "拡張子なし": b"\x00\x01\x02" * 100,
}


@pytest.fixture
def files(monkeypatch, tmp_path):
    wd, derived = tmp_path / "world", tmp_path / "derived"
    wd.mkdir()
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(derived))
    monkeypatch.setattr(worlds, "world_dir", lambda w: wd)
    past = time.time() - 60   # 更新直後のファイルはキャッシュに載らないので、載る条件にする
    for rel, raw in SOURCES.items():
        (wd / rel).write_bytes(raw)
        os.utime(wd / rel, (past, past))
    with worlds.reading_staged_derived(W):
        md = worlds.derived_md_dir(W)
    md.mkdir(parents=True)
    (md / "架空の表.xlsx.md").write_text("# 架空の表\n\n変換した本文\n", encoding="utf-8")
    return [(wd / rel, rel) for rel in SOURCES]


def _index_texts(files) -> dict:
    """索引の段と同じ列挙（キャッシュ越し）から組み立てた、文書ごとの埋め込みの対象の断片。"""
    out = {rel: [] for _rp, rel in files}
    with worlds.reading_staged_derived(W):
        derived = worlds.derived_rag_dir(W)
        for d in corpus_docs.iter_world_documents(W, include_rag=True, root=worlds.world_dir(W), files=files):
            chunks, _ = doc_chunks._iter_doc_chunk_records(W, d, derived, rag_chunks._rag_chunk_source_exts())
            out[d["name"]] = [text for _cid, _body, text, skip in chunks or () if not skip]
    return out


def _early_texts(files) -> dict:
    early = embed_early.EarlyEmbed(W)
    return {rel: list(early._texts(rp, rel)) for rp, rel in files}


def test_early_texts_do_not_open_the_classification_cache(files, monkeypatch):
    opened, real = [], search_cache._connect
    monkeypatch.setattr(search_cache, "_connect", lambda world: opened.append(world) or real(world))
    texts = _early_texts(files)
    assert opened == []
    assert "変換した本文" in "".join(texts["架空の表.xlsx"])


def test_early_texts_match_the_index_step(files):
    early = _early_texts(files)
    assert early == _index_texts(files)
    for rel in ("処理.py", ".env", "判別不能.txt", "拡張子なし", "未変換.docx"):
        assert early[rel] == [], rel
    assert early["設計.md"] and early["メモ.txt"]


def test_broken_classification_cache_does_not_affect_early_texts(files):
    expected = _early_texts(files)
    cache_dir = worlds.derived_dir(W) / "search_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "cache.sqlite3").write_bytes("壊れた内容".encode() * 200)
    assert _early_texts(files) == expected
