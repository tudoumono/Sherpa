"""ES チャンクの来歴メタ・索引対象の選択。"""
from __future__ import annotations

import json

import pytest
from _es_index_meta import _EC, _F32_013, _NEIGHBOR_KEYS, _doc, _index_env, _path_rules_without_db

from sherpa import embeddings
from sherpa import worlds as sherpa_worlds
from sherpa.es import build, doc_replace, embed_keep, indices, search
from sherpa.es import doc_chunks as es_doc_chunks
from sherpa.ingest import importance, text_kind
from tests._replace_row import offline_row


def _write_meta(md, **meta):
    (md.parent / f"{md.name}.meta.json").write_text(json.dumps(meta), encoding="utf-8")


# ---- 来歴メタ（_provenance_meta / mapping / _parse_hits） ----

def test_provenance_meta_from_sidecar(tmp_path):
    def md_with(name, meta):
        md = tmp_path / name
        md.write_text("x", encoding="utf-8")
        if meta is not None:
            _write_meta(md, **meta)
        return {"md_path": str(md)}

    merged = md_with("a.docx.md", {
        "arm": "ooxml", "method": "ooxml", "confidence": 1.0, "notes": [], "merge": "deterministic-v1",
        "conflicts": [{"type": "numeric_only_in_secondary", "value": "9"}],
        "arms": [{"name": "ooxml"}, {"name": "markitdown"}]})
    assert es_doc_chunks._provenance_meta(merged) == {
        "extraction_method": "ooxml", "confidence": 1.0, "has_conflicts": True}
    no_conflicts_key = md_with("scan.png.md", {
        "arm": "ocr", "method": "ocr", "confidence": 0.4, "notes": ["numeric_verified=false"]})
    assert es_doc_chunks._provenance_meta(no_conflicts_key) == {"extraction_method": "ocr", "confidence": 0.4}
    empty_conflicts = md_with("b.docx.md", {"method": "ooxml", "confidence": 1.0, "conflicts": []})
    assert es_doc_chunks._provenance_meta(empty_conflicts)["has_conflicts"] is False
    assert es_doc_chunks._provenance_meta({"md_path": None}) == {}
    assert es_doc_chunks._provenance_meta({}) == {}
    assert es_doc_chunks._provenance_meta(md_with("c.md", None)) == {}


def test_mapping_has_extraction_rag_chunk_and_neighbor_fields():
    props = indices._mapping(None, "kuromoji")["mappings"]["properties"]
    assert props["extraction_method"]["type"] == "keyword"
    assert props["confidence"]["type"] == "float"
    assert props["has_conflicts"]["type"] == "boolean"
    assert props["chunk_id"]["type"] == "keyword"
    assert props["locator"] == {"type": "object", "enabled": False}
    for key in ("previous_chunk_id", "next_chunk_id", "parent_id", "logical_record_id", "section_path"):
        assert props[key]["type"] == "keyword"


def test_parse_hits_passes_through_meta_and_omits_when_absent():
    res = {"hits": {"hits": [{"_score": 2.5, "_source": {
        "doc_id": "a.docx", "line": 3, "text": "本文", "ext": ".docx",
        "extraction_method": "ocr", "confidence": 0.4, "has_conflicts": True}}]}}
    hit = search._parse_hits(res)[0]
    assert (hit["extraction_method"], hit["confidence"], hit["has_conflicts"]) == ("ocr", 0.4, True)

    plain = {"hits": {"hits": [{"_score": 1.0, "_source": {
        "doc_id": "a.cbl", "line": 1, "text": "行", "ext": ".cbl"}}]}}
    assert search._parse_hits(plain)[0] == {"doc_id": "a.cbl", "line": 1, "text": "行", "score": 1.0, "ext": ".cbl"}
    assert not any(k in search._parse_hits(plain)[0] for k in _NEIGHBOR_KEYS)

    rag = {"hits": {"hits": [{"_score": 3.0, "_source": {
        "doc_id": "a.docx", "text": "本文", "ext": ".docx", "chunk_id": "rc2",
        "locator": {"sheet": "S1", "cell_range": "B12"},
        "previous_chunk_id": "rc1", "next_chunk_id": "rc3", "parent_id": "region1",
        "logical_record_id": "lr1", "section_path": ["見出し1"]}}]}}
    hit = search._parse_hits(rag)[0]
    assert hit["chunk_id"] == "rc2" and hit["locator"] == {"sheet": "S1", "cell_range": "B12"}
    assert hit["line"] is None
    assert (hit["previous_chunk_id"], hit["next_chunk_id"], hit["parent_id"]) == ("rc1", "rc3", "region1")
    assert hit["logical_record_id"] == "lr1" and hit["section_path"] == ["見出し1"]


# ---- index_world: チャンク body への搬送 ----

def test_index_world_carries_provenance_to_chunks(monkeypatch, tmp_path):
    md = tmp_path / "a.docx.md"
    md.write_text("行1\n行2", encoding="utf-8")
    _write_meta(md, method="markitdown", confidence=0.6,
                conflicts=[{"type": "numeric_only_in_secondary", "value": "9"}])
    docs = [_doc("a.docx", md_path=str(md)), _doc("b.md")]
    bulk = _index_env(monkeypatch, docs, read=lambda w, d: (md.read_text(encoding="utf-8") if d["md_path"]
                                                           else "ソース本文1\nソース本文2"))
    monkeypatch.setattr(sherpa_worlds, "derived_rag_dir", lambda w: tmp_path)   # rag_chunks 無し＝legacy 縮退
    r = build.index_world("w", row=offline_row("w"))
    assert r["indexed"] == 2 and r["chunks"] == 2
    a_chunks, b_chunks = bulk.of("a.docx"), bulk.of("b.md")
    assert a_chunks and all(c["extraction_method"] == "markitdown" and c["confidence"] == 0.6
                            and c["has_conflicts"] is True for c in a_chunks)
    assert b_chunks and all("extraction_method" not in c and "confidence" not in c
                            and "has_conflicts" not in c for c in b_chunks)


@pytest.mark.parametrize("resolved", ["with_rule", "no_control_file"])
def test_index_world_carries_importance_meta_to_chunks(monkeypatch, tmp_path, resolved):
    bulk = _index_env(monkeypatch, [_doc("a.md"), _doc("b.md")])
    monkeypatch.setattr(sherpa_worlds, "world_dir", lambda w: tmp_path)
    res = importance.Resolution(value="高", reason="契約書", config_path="_重要度.txt", rule_line=1)
    mapping = {"a.md": res} if resolved == "with_rule" else {}
    monkeypatch.setattr(importance, "resolve_for_world", lambda w, root=None: mapping)
    assert build.index_world("w", row=offline_row("w"))["indexed"] == 2
    for doc_id in ("a.md", "b.md"):
        chunks = bulk.of(doc_id)
        assert chunks
        if doc_id == "a.md" and mapping:
            assert all(c["importance"] == "高" and c["importance_reason"] == "契約書" for c in chunks)
        else:
            assert all("importance" not in c and "importance_reason" not in c for c in chunks)


def test_index_world_pass2_progress_resets_to_zero_and_advances_for_excluded_docs(monkeypatch):
    _index_env(monkeypatch, [_doc("skip.md", state="unreadable"), _doc("a.md")])
    calls = []
    r = build.index_world("w", progress=lambda done, total: calls.append((done, total)), row=offline_row("w"))
    assert r["indexed"] == 1
    assert calls[0] == (0, 2) and (1, 2) in calls and calls[-1] == (2, 2)


def test_index_world_excludes_unreadable_documents_even_if_reread_succeeds(monkeypatch):
    bulk = _index_env(monkeypatch, [_doc("bad.cbl", state="unreadable"), _doc("ok.md")],
                      read=lambda w, d: "本文")
    assert build.index_world("w", row=offline_row("w"))["indexed"] == 1
    assert {b["doc_id"] for b in bulk.bodies} == {"ok.md"}


@pytest.mark.parametrize("docs,texts,excluded,kept", [
    ([_doc("a.cbl", branch="source"), _doc("b.md", branch="office")],
     {"a.cbl": "コード本文", "b.md": "資料本文"}, "a.cbl", "b.md"),
    ([_doc("app.py", branch="source", doctype=text_kind.CODE_DOCTYPE_LABEL), _doc("note.md", branch="office", doctype="設計書")],
     {"app.py": "汎用コード本文", "note.md": "設計書本文"}, "app.py", "note.md"),
], ids=["branch_source", "light_text_code_label"])
def test_index_world_does_not_send_source(monkeypatch, tmp_path, docs, texts, excluded, kept):
    bulk = _index_env(monkeypatch, docs, read=lambda w, d: texts[d["name"]], ec=_EC, tmp_path=tmp_path)
    embed_calls = []

    def fake_embed(texts_, ec, **kw):
        embed_calls.append([t for t in texts_ if t not in embed_keep.REF_TEXTS])
        return [[0.1, 0.2, 0.3] for _ in texts_]

    monkeypatch.setattr(embeddings, "embed", fake_embed)
    r = build.index_world("w", row=offline_row("w"))
    assert bulk.of(excluded) == []                              # ES に送らない
    assert embed_calls == [[texts[kept]]]                       # 除外側のテキストは embed にも渡さない
    assert bulk.of(kept) and all(c.get("embedding") == _F32_013 for c in bulk.of(kept))
    assert r["indexed"] == 1 and r["vectors"] is True


def test_index_world_sends_stage2_text_docs_without_embedding_them(monkeypatch, tmp_path):
    """第 2 段（csv・log などのテキスト資料）は ES に送る（40 行チャンク）が、埋め込みには渡さない。第 1 段（汎用コード）は読まず送らない。"""
    docs = [_doc("app.py", branch="source", doctype=text_kind.CODE_DOCTYPE_LABEL),
            _doc("data.csv", branch="office", doctype=text_kind.DOCUMENT_DOCTYPE_LABEL),
            _doc("note.md", branch="office", doctype="設計書")]
    texts = {"app.py": "コード", "data.csv": "a,b\n1,2", "note.md": "設計書本文"}
    read_calls = []

    def fake_read(w, d):
        read_calls.append(d["name"])
        return texts[d["name"]]

    bulk = _index_env(monkeypatch, docs, read=fake_read, ec=_EC, tmp_path=tmp_path)
    embed_calls = []

    def fake_embed(texts_, ec, **kw):
        embed_calls.append([t for t in texts_ if t not in embed_keep.REF_TEXTS])
        return [[0.1, 0.2, 0.3] for _ in texts_]

    monkeypatch.setattr(embeddings, "embed", fake_embed)
    r = build.index_world("w", row=offline_row("w"))
    assert "app.py" not in read_calls and set(read_calls) == {"data.csv", "note.md"}
    assert r["indexed"] == 2 and r["chunks"] == 2 and "error" not in r
    assert {b["doc_id"] for b in bulk.bodies} == {"data.csv", "note.md"}
    assert bulk.of("data.csv") and all("embedding" not in c for c in bulk.of("data.csv"))
    assert embed_calls == [[texts["note.md"]]]                  # テキスト資料は embed に渡さない
    assert all(c.get("embedding") == _F32_013 for c in bulk.of("note.md"))


def test_index_world_excludes_source_only_world_without_reading_them(monkeypatch):
    docs = [_doc("app.py", branch="source", doctype=text_kind.CODE_DOCTYPE_LABEL),
            _doc("a.cbl", branch="source")]
    read_calls = []

    def fake_read(w, d):
        read_calls.append(d["name"])
        return "本文"

    bulk = _index_env(monkeypatch, docs, read=fake_read)
    r = build.index_world("w", row=offline_row("w"))
    assert read_calls == []
    assert r["indexed"] == 0 and r["chunks"] == 0 and "error" not in r   # ソースだけの資料フォルダは異常（no_chunks）にしない
    assert bulk.bodies == []


def test_index_world_marks_index_as_source_excluded(monkeypatch):
    _index_env(monkeypatch, [_doc("a.md", branch="office")])
    emeta_at_create = {}
    monkeypatch.setattr(indices, "ensure_index",
                        lambda w, dim=None, emeta=None: emeta_at_create.update(emeta or {}) or True)
    build.index_world("w", row=offline_row("w"))
    assert emeta_at_create["source_excluded"] is True


def test_replace_document_for_source_deletes_leftover_chunks_and_adds_none(monkeypatch, tmp_path):
    from _es_doc_fake import CONTENT_SIG, DocEs, patch_env
    es = DocEs(docs={"a.cbl#1": {"doc_id": "a.cbl", "text": "古い"}, "b.md#1": {"doc_id": "b.md", "text": "ほか"}})
    patch_env(monkeypatch, tmp_path, es, None, branch="source")
    r = doc_replace.replace_documents("w", [("a.cbl", tmp_path / "a.cbl")], content_sig=CONTENT_SIG, row=offline_row("w"))
    assert "error" not in r and r["chunks"] == 0 and r["deleted"] == 1 and r["doc_count"] == 1
    assert es.visible("a.cbl") == set() and es.visible("b.md") == {"b.md#1"}
