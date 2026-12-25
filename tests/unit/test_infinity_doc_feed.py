"""Infinity の作り直しで、Pass1 が組み立てた断片を Pass2 が使い回す試験。
入口は `build.index_world`。偽物は `test_infinity_ahead` と同じ（設定の保存先・HTTP を開く所・ES だけ）。
"""
from __future__ import annotations

from collections import Counter

import pytest
from test_infinity_ahead import many
from test_infinity_embedding import W, _build, env

from sherpa import worlds
from sherpa.es import base, build, doc_chunks, doc_feed, doc_marks
from sherpa.ingest import importance


@pytest.fixture
def counted(many, monkeypatch, tmp_path):
    """断片を組み立てた回数を `reads`、公開した部分更新の控えを `marks` に残す。重要度は 1 文書にだけ付ける。"""
    r = many
    r.reads, r.marks = Counter(), []
    records = doc_chunks._iter_doc_chunk_records

    def counting(world, d, *args):
        r.reads[d["name"]] += 1
        return records(world, d, *args)

    monkeypatch.setattr(doc_chunks, "_iter_doc_chunk_records", counting)
    monkeypatch.setattr(build, "_OVERLAP_MIN_CHUNKS", 4)
    monkeypatch.setattr(build, "_write_marks", lambda world, idx, marks, row: r.marks.append(marks))
    monkeypatch.setattr(worlds, "world_dir", lambda w, *a, **k: tmp_path)
    monkeypatch.setattr(importance, "resolve_for_world", lambda w, root=None: {"d03.md": {"importance": "high", "reason": "x"}})
    monkeypatch.setattr(importance, "public_fields", lambda found: {"importance": found["importance"]} if found else {})
    http = base._http

    def one_by_one(*args):   # 偽の ES は同時の bulk を受けられない
        with r.changed:
            return http(*args)

    monkeypatch.setattr(base, "_http", one_by_one)
    r.texts["d05.md"] = " "
    r.texts["d08.md"] = "\n".join(f"行{i}" for i in range(400))   # 10 断片
    return r


def _published(r) -> list:
    es = r.env.es["B"]
    return sorted(zip(es.ids[es.pub_name], es.published_bodies()), key=lambda row: row[0])


def _reread(r, monkeypatch) -> tuple:
    """使い回さずに作り直した、公開した中身と控え。"""
    with monkeypatch.context() as m:
        m.setattr(doc_feed, "_HOLD_DOC_MAX_BYTES", 0)
        assert _build(r.slot).get("error") is None
    return _published(r), r.marks[-1]


def test_healthy_documents_are_read_once_and_the_index_is_unchanged(counted, monkeypatch):
    r = counted
    assert _build(r.slot).get("error") is None
    assert r.reads == {name: 2 if name == "d05.md" else 1 for name in r.texts}
    shared = _published(r), r.marks[-1]
    assert len(shared[0]) == 32 and [b["doc_id"] for _i, b in shared[0] if "importance" in b] == ["d03.md"]
    assert r.marks[-1]["d05.md"].degraded == "empty_text"
    r.reads.clear()
    assert _reread(r, monkeypatch) == shared
    assert r.reads == {name: 2 for name in r.texts}


def test_only_the_document_over_the_limit_is_read_again(counted, monkeypatch):
    r = counted
    monkeypatch.setattr(doc_feed, "_HOLD_DOC_MAX_BYTES", 12 * 1024)
    assert _build(r.slot).get("error") is None
    assert {name for name, n in r.reads.items() if n != 1} == {"d05.md", "d08.md"}
    over = _published(r), r.marks[-1]
    assert _reread(r, monkeypatch) == over


def test_document_changed_after_its_mark_keeps_the_older_mark(counted, monkeypatch):
    """印を取った後に変わった文書は、控えが今の中身と一致しない（次の部分更新が拾う）。"""
    r = counted
    records = doc_chunks._iter_doc_chunk_records

    def change_then_read(world, d, *args):
        if d["name"] == "d02.md":
            r.texts["d02.md"] = "変わった本文"
        return records(world, d, *args)

    monkeypatch.setattr(doc_chunks, "_iter_doc_chunk_records", change_then_read)
    assert _build(r.slot).get("error") is None
    assert "変わった本文" in [b["text"] for _i, b in _published(r)]
    now = doc_marks.doc_mark(W, {"name": "d02.md", "branch": "office"}, None, frozenset(), {})
    assert r.marks[-1]["d02.md"].mark != now


def test_held_records_stay_under_the_limit_and_are_released(monkeypatch):
    docs = [{"name": f"d{i}"} for i in range(8)]
    monkeypatch.setattr(doc_marks, "doc_mark", lambda w, d, *a: d["name"])
    monkeypatch.setattr(doc_chunks, "_iter_doc_chunk_records",
                        lambda w, d, *a: (iter([(d["name"], {"text": "本文"}, "本文", False)]), None))
    one = doc_feed._size({"text": "本文"}, "本文")
    monkeypatch.setattr(doc_feed, "_HOLD_MAX_BYTES", 3 * one)
    feed = doc_feed.DocFeed(W, None, frozenset(), {}, share=True)
    assert feed.waiting()
    for d in docs[:5]:
        list(feed.read(d))
    assert feed._held == 3 * one and not feed.waiting()
    for d in docs[:5]:
        mark, records, _degraded = feed.take(d)
        assert mark == d["name"] and [r[0] for r in records] == [d["name"]]
    assert feed._held == 0 and feed.waiting()
    list(feed.read(docs[5]))
    assert feed._held == one


def test_document_over_the_limit_can_be_taken_before_it_is_finished(monkeypatch):
    monkeypatch.setattr(doc_marks, "doc_mark", lambda w, d, *a: "m")
    monkeypatch.setattr(doc_chunks, "_iter_doc_chunk_records",
                        lambda w, d, *a: (((str(i), {"text": "本文"}, "本文", False) for i in range(6)), None))
    monkeypatch.setattr(doc_feed, "_HOLD_DOC_MAX_BYTES", 2 * doc_feed._size({"text": "本文"}, "本文"))
    feed = doc_feed.DocFeed(W, None, frozenset(), {}, share=True)
    reading = feed.read({"name": "big"})
    next(reading), next(reading)
    assert feed.waiting()
    next(reading)
    assert not feed.waiting() and len(list(feed.take({"name": "big"})[1])) == 6
    assert len(list(reading)) == 3 and feed.waiting() and feed._held == 0


def test_temporary_read_failure_does_not_hide_document(counted, monkeypatch):
    counted.texts["d02.md"] = counted.texts["d00.md"]
    from sherpa import doc_text
    read = doc_text.read_world_doc_text

    def read_after_first(world, d):
        if d["name"] == "d02.md" and counted.reads["d02.md"] == 1:
            return None
        return read(world, d)

    monkeypatch.setattr(doc_text, "read_world_doc_text", read_after_first)
    assert _build(counted.slot).get("error") is None
    assert any(b["doc_id"] == "d02.md" for _, b in _published(counted))
    assert not counted.marks[-1]["d02.md"].degraded


def test_large_nested_locator_counts_towards_limit():
    body = {"text": "x", "locator": {"sheet": "a" * 65536}}
    assert doc_feed._size(body, "x") >= 65536


def test_missing_provenance_can_be_read_again(tmp_path, monkeypatch):
    from sherpa import doc_text
    monkeypatch.setattr(doc_text, "read_world_doc_text", lambda w, d: "本文")
    d = {"name": "doc.md", "md_path": tmp_path / "doc.md"}
    feed = doc_feed.DocFeed(W, None, frozenset(), {}, share=True)
    assert "extraction_method" not in list(feed.read(d))[0][1]
    (tmp_path / "doc.md.meta.json").write_text('{"method":"table"}', encoding="utf-8")
    assert list(feed.take(d)[1])[0][1]["extraction_method"] == "table"


def test_rag_document_does_not_reuse_line_fallback(tmp_path, monkeypatch):
    from sherpa import doc_text
    text = "先行"
    monkeypatch.setattr(doc_text, "read_world_doc_text", lambda w, d: text)
    d = {"name": "doc.pdf"}
    feed = doc_feed.DocFeed(W, tmp_path, frozenset({".pdf"}), {}, share=True)
    assert list(feed.read(d))[0][1]["text"] == "先行"
    text = "再読"
    assert list(feed.take(d)[1])[0][1]["text"] == "再読"
