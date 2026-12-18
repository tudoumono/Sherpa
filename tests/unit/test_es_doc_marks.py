"""`es.doc_marks.doc_mark`（文書ごとの「ES に入れる中身の印」）が、断片を変えるものの変化を全部拾い、変わらないときは同じ値を返すこと。"""
from __future__ import annotations

from pathlib import Path

import pytest

from sherpa.es import doc_marks
from sherpa.ingest import importance

_RAG_EXTS = frozenset({".docx"})


def _world(tmp_path: Path) -> tuple[Path, Path]:
    wd, rag = tmp_path / "w", tmp_path / "rag"
    (wd / "設計").mkdir(parents=True)
    (rag / "設計").mkdir(parents=True)
    (wd / "設計" / "a.docx").write_bytes(b"")
    (rag / "設計" / "a.docx.rag.md").write_text("<!-- chunk:c1 -->\n本文\n", encoding="utf-8")
    (rag / "設計" / "a.docx.rag.md.meta.json").write_text('{"method": "ooxml"}', encoding="utf-8")
    (rag / "設計" / "a.docx.rag_chunks.jsonl").write_text('{"chunk_id": "c1"}\n', encoding="utf-8")
    (wd / "設計" / "b.md").write_text("メモ\n", encoding="utf-8")
    return wd, rag


def _docs(rag: Path) -> dict:
    return {"a": {"name": "設計/a.docx", "branch": "office", "doctype": "Word", "top_scope": "設計",
                  "md_path": str(rag / "設計" / "a.docx.rag.md")},
            "b": {"name": "設計/b.md", "branch": "office", "doctype": "設計書", "top_scope": "設計", "md_path": None}}


@pytest.mark.parametrize("change", ["rag_md", "rag_chunks", "meta", "importance", "doctype", "text"])
def test_each_input_changes_the_mark_and_nothing_else_does(monkeypatch, tmp_path, change):
    wd, rag = _world(tmp_path)
    monkeypatch.setattr("sherpa.worlds.world_dir", lambda w: wd)
    docs = _docs(rag)
    res: dict = {}

    def marks():
        return {k: doc_marks.doc_mark("w", d, rag, _RAG_EXTS, res) for k, d in docs.items()}

    before = marks()
    assert before == marks()
    target = "b" if change == "text" else "a"
    if change == "rag_md":
        (rag / "設計" / "a.docx.rag.md").write_text("<!-- chunk:c1 -->\n本文が変わった\n", encoding="utf-8")
    elif change == "rag_chunks":
        (rag / "設計" / "a.docx.rag_chunks.jsonl").write_text('{"chunk_id": "c1", "x": 1}\n', encoding="utf-8")
    elif change == "meta":
        (rag / "設計" / "a.docx.rag.md.meta.json").write_text('{"method": "vision"}', encoding="utf-8")
    elif change == "importance":
        res["設計/a.docx"] = importance.Resolution("高", None, "_重要度.txt", 1)
    elif change == "doctype":
        docs["a"] = {**docs["a"], "doctype": "Excel"}
    else:
        (wd / "設計" / "b.md").write_text("メモが変わった\n", encoding="utf-8")
    after = marks()
    assert after[target] != before[target]
    assert all(after[k] == before[k] for k in docs if k != target)


def test_source_and_unreadable_documents_have_no_mark(tmp_path):
    assert doc_marks.doc_mark("w", {"name": "x.cbl", "branch": "source"}, tmp_path, _RAG_EXTS, {}) is None
    assert doc_marks.doc_mark("w", {"name": "y.md", "state": "unreadable"}, tmp_path, _RAG_EXTS, {}) is None
