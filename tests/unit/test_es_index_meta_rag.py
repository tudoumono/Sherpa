"""検索用チャンクの読み取り・検証と索引時の縮退。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from _es_index_meta import _NEIGHBOR_KEYS, _doc, _index_env, _path_rules_without_db

from sherpa import corpus_docs, doc_text, json_io
from sherpa import worlds as sherpa_worlds
from sherpa.es import build, doc_chunks, row_groups
from sherpa.es import rag_chunks as es_rag_chunks
from tests._replace_row import offline_row

# ---- rag_chunks / rag.md の安全な読み取りと検証 ----

def test_rag_chunk_source_exts_limited_to_office_pdf():
    exts = es_rag_chunks._rag_chunk_source_exts()
    assert {".docx", ".pdf", ".xlsx", ".pptx"} <= set(exts)
    assert not {".cbl", ".jcl", ".txt", ".md"} & set(exts)         # ソース/テキストは同名 sidecar があっても拾わない


def test_rag_chunk_es_id_is_namespaced_by_doc_id():
    id_a = es_rag_chunks._rag_chunk_es_id("a.docx", "dup-chunk-id")
    assert id_a != es_rag_chunks._rag_chunk_es_id("b.docx", "dup-chunk-id")
    assert id_a == es_rag_chunks._rag_chunk_es_id("a.docx", "dup-chunk-id")


@pytest.mark.parametrize("func,suffix,kind", [
    (es_rag_chunks._safe_rag_chunks_path, ".rag_chunks.jsonl", "absent"),
    (es_rag_chunks._safe_rag_chunks_path, ".rag_chunks.jsonl", "regular"),
    (es_rag_chunks._safe_rag_chunks_path, ".rag_chunks.jsonl", "symlink"),
    (es_rag_chunks._safe_rag_md_path, ".rag.md", "absent"),
    (es_rag_chunks._safe_rag_md_path, ".rag.md", "regular"),
    (es_rag_chunks._safe_rag_md_path, ".rag.md", "symlink"),
])
def test_safe_rag_sidecar_path(tmp_path, func, suffix, kind):
    derived = tmp_path / "derived"
    derived.mkdir()
    target = derived / f"a.docx{suffix}"
    if kind == "regular":
        target.write_text("x", encoding="utf-8")
    elif kind == "symlink":
        outside = tmp_path / "outside"
        outside.write_text("<!-- chunk:c1 -->\nx\n", encoding="utf-8")
        target.symlink_to(outside)
    path, reason = func(derived, "a.docx")
    if kind == "absent":
        assert path is None and reason is None                     # 旧 world の未再 sync は報告対象ではない
    elif kind == "regular":
        assert path == target.resolve() and reason is None
    else:
        assert path is None and reason == "symlink_rejected"


@pytest.mark.parametrize("md,expected_bodies,expected_reason", [
    ("見出し\n\n<!-- chunk:c1 -->\n本文1\n\n<!-- chunk:c2 -->\n本文2\n", {"c1": "本文1", "c2": "本文2"}, None),
    ("旧形式の本文だけ\n", {}, "rag_md_no_anchors"),
    ("<!-- chunk:c1 -->\nA\n<!-- chunk:c1 -->\nB\n", {}, "rag_md_duplicate_anchor"),
])
def test_parse_rag_md_chunks(md, expected_bodies, expected_reason):
    assert es_rag_chunks._parse_rag_md_chunks(md) == (expected_bodies, expected_reason)


def test_chunk_locator_and_context_meta():
    first = {"sheet": "S1", "cell_range": "A1"}
    assert es_rag_chunks._chunk_locator({"citations": [{"locator": first}, {"locator": {"sheet": "S1"}}]}) == first
    for chunk in ({}, {"citations": []}, {"citations": [{"evidence_id": "e1"}]}):
        assert es_rag_chunks._chunk_locator(chunk) is None
    full = {"previous_chunk_id": "a", "next_chunk_id": "b", "parent_id": "p",
            "logical_record_id": "l", "section_path": ["見出し1", "見出し2"]}
    assert es_rag_chunks._chunk_context_meta(full) == full
    assert es_rag_chunks._chunk_context_meta({}) == {}
    # 型不正はキーを立てないだけ（無効化しない）
    assert es_rag_chunks._chunk_context_meta({"previous_chunk_id": 123, "parent_id": "", "section_path": "x"}) == {}
    assert es_rag_chunks._chunk_context_meta({"section_path": ["ok", 5]}) == {}
    assert es_rag_chunks._chunk_context_meta({"section_path": []}) == {}


_ROW1 = {"chunk_id": "rc1", "source_rel_path": "a.docx", "citations": [{"locator": {"sheet": "S1"}}]}


def _write_jsonl(path, *rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _write_rag_md(path, *chunks):
    lines = []
    for chunk_id, body in chunks:
        lines += [f"<!-- chunk:{chunk_id} -->", body, ""]
    path.write_text("\n".join(lines), encoding="utf-8")


def _rag_pair(tmp_path, rows=(_ROW1,), chunks=(("rc1", "本文"),)):
    p, md = tmp_path / "a.docx.rag_chunks.jsonl", tmp_path / "a.docx.rag.md"
    _write_jsonl(p, *rows)
    _write_rag_md(md, *chunks)
    return p, md


def test_validate_rag_chunks_builds_entries_without_line(tmp_path):
    p, md = _rag_pair(tmp_path)
    ids, bodies, texts, reason = row_groups._validate_rag_chunks(p, md, "a.docx", {"doc_id": "a.docx", "ext": ".docx"})
    assert reason is None
    assert ids == [es_rag_chunks._rag_chunk_es_id("a.docx", "rc1")] and texts == ["本文"]
    assert bodies == [{"doc_id": "a.docx", "ext": ".docx", "chunk_id": "rc1", "text": "本文",
                       "locator": {"sheet": "S1"}}]


def test_validate_rag_chunks_omits_locator_and_context_meta_when_absent(tmp_path):
    p, md = _rag_pair(tmp_path, rows=({"chunk_id": "rc1", "source_rel_path": "a.docx"},))
    _, bodies, _, reason = row_groups._validate_rag_chunks(p, md, "a.docx", {"doc_id": "a.docx"})
    assert reason is None                                            # 隣接キーが無くても縮退しない
    assert "locator" not in bodies[0] and not any(k in bodies[0] for k in _NEIGHBOR_KEYS)


def test_validate_rag_chunks_includes_context_meta_when_present(tmp_path):
    p, md = _rag_pair(tmp_path, rows=({
        "chunk_id": "rc1", "source_rel_path": "a.docx", "previous_chunk_id": "rc0", "next_chunk_id": "rc2",
        "parent_id": "region1", "logical_record_id": "lr1", "section_path": ["見出し1"]},))
    _, bodies, _, reason = row_groups._validate_rag_chunks(p, md, "a.docx", {"doc_id": "a.docx"})
    assert reason is None
    assert (bodies[0]["previous_chunk_id"], bodies[0]["next_chunk_id"], bodies[0]["parent_id"]) == ("rc0", "rc2", "region1")
    assert bodies[0]["logical_record_id"] == "lr1" and bodies[0]["section_path"] == ["見出し1"]


_ROW_A = {"chunk_id": "rc1", "source_rel_path": "a.docx"}


@pytest.mark.parametrize("rows,chunks,reason", [
    ([{"source_rel_path": "a.docx"}], [("rc1", "本文")], "missing_chunk_id"),
    ([_ROW_A], [("rc-other", "本文")], "rag_md_anchor_missing"),
    ([_ROW_A], [("rc1", "本文"), ("rc-surplus", "余剰")], "rag_md_anchor_surplus"),
    ([_ROW_A], [("rc1", "本文A"), ("rc1", "本文B")], "rag_md_duplicate_anchor"),
    (["not", "a", "dict"], [("rc1", "本文")], "row_not_object"),
    ([{"chunk_id": "rc1", "source_rel_path": "b.docx"}], [("rc1", "本文")], "source_rel_path_mismatch"),
    ([{"chunk_id": "dup", "source_rel_path": "a.docx"}] * 2, [("dup", "本文")], "duplicate_chunk_id"),
])
def test_validate_rag_chunks_invalidates_whole_file(tmp_path, rows, chunks, reason):
    p, md = _rag_pair(tmp_path, rows=rows, chunks=chunks)
    ids, bodies, texts, got = row_groups._validate_rag_chunks(p, md, "a.docx", {"doc_id": "a.docx"})
    assert got == reason and ids == [] and bodies == [] and texts == []


def test_validate_rag_chunks_other_invalid_states(tmp_path):
    p, md = _rag_pair(tmp_path)
    p.write_text(json.dumps(_ROW1) + "\nnot json\n", encoding="utf-8")        # 2 行目が壊れていれば 1 行目も採らない
    ids, bodies, _, reason = row_groups._validate_rag_chunks(p, md, "a.docx", {})
    assert reason == "invalid_json" and ids == [] and bodies == []

    p, md = _rag_pair(tmp_path, rows=({"chunk_id": "rc1", "search_text": "旧", "source_rel_path": "a.docx"},))
    md.write_text("# AI検索用文書\n\n旧形式のrag.md本文（アンカー無し）\n", encoding="utf-8")
    assert row_groups._validate_rag_chunks(p, md, "a.docx", {})[3] == "rag_md_no_anchors"

    p, md = _rag_pair(tmp_path)
    ids, _, _, reason = row_groups._validate_rag_chunks(tmp_path / "missing.rag_chunks.jsonl", md, "a.docx", {})
    assert reason in {"stat_failed", "read_failed"} and ids == []
    ids, _, _, reason = row_groups._validate_rag_chunks(p, None, "a.docx", {})
    assert reason == "rag_md_missing" and ids == []


@pytest.mark.parametrize("attr,value,rows,chunks,reason", [
    ("_RAG_CHUNKS_MAX_ROWS", 2, [{"chunk_id": f"rc{i}", "source_rel_path": "a.docx"} for i in range(5)],
     [(f"rc{i}", "x") for i in range(5)], "too_many_rows"),
    ("_RAG_CHUNK_SEARCH_TEXT_MAX_CHARS", 10, [_ROW_A], [("rc1", "x" * 100)], "search_text_too_long"),
    ("_RAG_MD_FILE_CAP_BYTES", 4, [_ROW1], [("rc1", "本文")], "rag_md_too_large"),
])
def test_validate_rag_chunks_limits(monkeypatch, tmp_path, attr, value, rows, chunks, reason):
    p, md = _rag_pair(tmp_path, rows=rows, chunks=chunks)
    monkeypatch.setattr(es_rag_chunks, attr, value)
    assert row_groups._validate_rag_chunks(p, md, "a.docx", {})[3] == reason


def test_validate_rag_chunks_jsonl_line_too_large(monkeypatch, tmp_path):
    p, md = _rag_pair(tmp_path)
    monkeypatch.setattr(es_rag_chunks, "_RAG_CHUNKS_LINE_CAP_BYTES", len(p.read_text(encoding="utf-8").rstrip("\n")) - 1)
    assert row_groups._validate_rag_chunks(p, md, "a.docx", {})[3] == "line_too_large"
    monkeypatch.setattr(es_rag_chunks, "_RAG_CHUNKS_LINE_CAP_BYTES", len(p.read_text(encoding="utf-8").rstrip("\n")))
    assert row_groups._validate_rag_chunks(p, md, "a.docx", {})[3] is None   # 境界ちょうどは通る


@pytest.fixture(scope="module")
def big_table_pair(tmp_path_factory):
    """展開後 32MiB 超（1 行は約 5KB）の正常な rag_chunks.jsonl と対の rag.md（大きな表の再現）。"""
    d = tmp_path_factory.mktemp("big_table")
    p, md = d / "a.xlsx.rag_chunks.jsonl", d / "a.xlsx.rag.md"
    pad = "セル値" * 500
    n = 0
    with p.open("w", encoding="utf-8") as jf, md.open("w", encoding="utf-8") as mf:
        while jf.tell() < 34 * 1024 * 1024:
            n += 1
            row = {"chunk_id": f"r{n}", "source_rel_path": "a.xlsx", "pad": pad,
                   "region_context": {"sheet": "S1", "cell_range": f"A{n}:E{n}"}}
            jf.write(json.dumps(row, ensure_ascii=False) + "\n")
            mf.write(f"<!-- chunk:r{n} -->\n行{n}\n\n")
    assert p.stat().st_size > 32 * 1024 * 1024
    return p, md, n


def test_validate_rag_chunks_accepts_large_table_with_small_lines(big_table_pair):
    p, md, n = big_table_pair
    ids, _, _, reason = row_groups._validate_rag_chunks(p, md, "a.xlsx", {})
    assert reason is None and len(ids) == n


def test_excerpts_region_for_chunk_reads_past_32mib(monkeypatch, big_table_pair):
    from sherpa import excerpts
    p, _md, n = big_table_pair
    monkeypatch.setattr(excerpts, "_rag_chunks_path", lambda world, doc_id: p)
    assert excerpts._region_for_chunk("w", "a.xlsx", f"r{n}") == {"sheet": "S1", "cell_range": f"A{n}:E{n}"}


def test_excerpts_span_counts_logical_lines_like_grep(monkeypatch, tmp_path):
    """U+2028 などを含む rag.md でも、grep と同じ論理行で span を chunk_id へ逆引きする。"""
    from sherpa import excerpts, worlds
    md = tmp_path / "a.xlsx.rag.md"
    md.write_text("<!-- chunk:r1 -->\n値\u2028続き\n値A\u2028\n値B\u2029\n\n<!-- chunk:r2 -->\n行2\n\n<!-- chunk:r3 -->\n行3\n",
                  encoding="utf-8")
    monkeypatch.setattr(worlds, "rag_md_path", lambda world, doc_id: md)
    from sherpa import grep_tool

    class _Reader:
        def lines(self, cap):
            yield from md.read_bytes().split(b"\n")[:-1]

    lines = list(grep_tool._logical_lines(_Reader(), cap=1 << 20))
    for anchor, owner in (("<!-- chunk:r3 -->", "r2"), ("行2", "r2")):
        span_line = lines.index(anchor) if anchor.startswith("<!--") else lines.index(anchor) + 1
        assert excerpts._chunk_id_from_rag_md_span("w", "a.xlsx", (span_line, span_line)) == owner


def test_validate_rag_chunks_does_not_slurp_jsonl_via_read_text(monkeypatch, tmp_path):
    p, md = _rag_pair(tmp_path)
    original_read_text = Path.read_text

    def _guarded(self, *a, **kw):
        if self == p:
            raise AssertionError("jsonl 側で read_text は呼ばない（逐次 open で読む）")
        return original_read_text(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", _guarded)
    assert row_groups._validate_rag_chunks(p, md, "a.docx", {})[3] is None


def _doc_records(derived):
    chunks, degraded = doc_chunks._iter_doc_chunk_records("w", _doc("a.docx"), derived, frozenset({".docx"}))
    return list(chunks or ()), degraded


def test_small_document_is_read_once_and_large_one_twice_with_same_records(monkeypatch, tmp_path):
    kinds = ["paragraph", "paragraph", "table_record", "table_record", "image"]
    rows = [{"chunk_id": f"rc{i}", "source_rel_path": "a.docx", "content_type": kind, "parent_id": "t1",
             "body": f"品名: 部品{i}", "section_path": ["見出し1"],
             "citations": [{"locator": {"sheet": "S1", "cell_range": f"A{i + 1}"}}]} for i, kind in enumerate(kinds)]
    p, _md = _rag_pair(tmp_path, rows=rows, chunks=[(f"rc{i}", f"本文{i}") for i in range(len(kinds))])
    size = sum(len(line) for line in p.read_text(encoding="utf-8").splitlines())
    opened = []
    real = json_io.open_text_maybe_gzip
    monkeypatch.setattr(json_io, "open_text_maybe_gzip", lambda path, **kw: opened.append(path) or real(path, **kw))
    results = {}
    for cap, reads in ((size, 1), (size - 1, 2), (0, 2)):            # 上限ちょうどまで使い回し、超えたら全行を読み直す
        monkeypatch.setattr(es_rag_chunks, "_RAG_CHUNKS_KEEP_MAX_CHARS", cap)
        opened.clear()
        results[cap] = _doc_records(tmp_path)
        assert len(opened) == reads
    assert results[size] == results[size - 1] == results[0]
    assert [body["chunk_id"] for _i, body, _t, _s in results[size][0]] == [f"rc{i}" for i in range(len(kinds))]


@pytest.mark.parametrize("cap", [0, 1024 * 1024])
def test_broken_last_row_yields_no_rag_records(monkeypatch, tmp_path, cap):
    p, _md = _rag_pair(tmp_path)
    p.write_text(json.dumps(_ROW1) + "\nnot json\n", encoding="utf-8")
    monkeypatch.setattr(es_rag_chunks, "_RAG_CHUNKS_KEEP_MAX_CHARS", cap)
    monkeypatch.setattr(doc_text, "read_world_doc_text", lambda w, d: "縮退の本文")
    records, degraded = _doc_records(tmp_path)
    assert degraded == {"doc": "a.docx", "reason": "invalid_json"}
    assert [text for _i, _b, text, _s in records] == ["縮退の本文"]


# ---- index_world: rag_chunks 優先・縮退・報告 ----

def _rag_world(monkeypatch, tmp_path, docs, *, read=lambda w, d: "legacy fallback body\n"):
    derived = tmp_path / "derived" / "md"
    derived.mkdir(parents=True)
    bulk = _index_env(monkeypatch, docs, read=read)
    monkeypatch.setattr(sherpa_worlds, "derived_md_dir", lambda w: derived)
    monkeypatch.setattr(sherpa_worlds, "derived_rag_dir", lambda w: derived)
    return derived, bulk


def test_index_world_rag_chunks_preferred_legacy_fallback_source_unchanged(monkeypatch, tmp_path):
    docs = [_doc("a.docx", md_path=str(tmp_path / "a.docx.md")), _doc("b.xlsx", md_path=str(tmp_path / "b.xlsx.md")),
            _doc("c.cbl")]
    texts = {"a.docx": "legacy body（使われないはず）", "b.xlsx": "legacy only body\n", "c.cbl": "ソース本文1\nソース本文2"}
    derived, bulk = _rag_world(monkeypatch, tmp_path, docs, read=lambda w, d: texts[d["name"]])
    (derived / "a.docx.rag_chunks.jsonl").write_text(json.dumps({
        "chunk_id": "rc1", "source_rel_path": "a.docx",
        "citations": [{"locator": {"sheet": "Sheet1", "cell_range": "B12"}}]}) + "\n", encoding="utf-8")
    _write_rag_md(derived / "a.docx.rag.md", ("rc1", "Excel の B12 セルは 1000 円"))
    # ソース文書に同名 sidecar があっても拡張子ゲートで読まない
    (derived / "c.cbl.rag_chunks.jsonl").write_text(json.dumps({
        "chunk_id": "should-not-be-used", "source_rel_path": "c.cbl"}) + "\n", encoding="utf-8")
    _write_rag_md(derived / "c.cbl.rag.md", ("should-not-be-used", "混入注意"))
    calls = []

    def fake_world_documents(w, include_rag=False):
        calls.append(include_rag)
        return docs

    monkeypatch.setattr(corpus_docs, "world_documents", fake_world_documents)
    r = build.index_world("w", row=offline_row("w"))
    assert r["indexed"] == 3
    assert r["rag_degraded"] == 0 and "rag_degraded_docs" not in r
    assert calls == [True]
    a_chunks, b_chunks, c_chunks = bulk.of("a.docx"), bulk.of("b.xlsx"), bulk.of("c.cbl")
    assert len(a_chunks) == 1 and a_chunks[0]["chunk_id"] == "rc1"
    assert a_chunks[0]["text"] == "Excel の B12 セルは 1000 円"
    assert a_chunks[0]["locator"] == {"sheet": "Sheet1", "cell_range": "B12"} and "line" not in a_chunks[0]
    assert len(b_chunks) == 1 and "chunk_id" not in b_chunks[0] and b_chunks[0]["line"] == 1
    assert "legacy only body" in b_chunks[0]["text"]
    assert c_chunks and all("chunk_id" not in c for c in c_chunks)
    assert not any("混入注意" in b.get("text", "") for b in bulk.bodies)


@pytest.mark.parametrize("jsonl,md_chunks,md_raw,max_rows,reason", [
    ("not json\n", [("rc1", "本文")], None, None, "invalid_json"),
    (json.dumps({"chunk_id": "rc1", "source_rel_path": "a.docx"}) + "\n", None, None, None, "rag_md_missing"),
    (json.dumps({"chunk_id": "rc1", "search_text": "旧形式の本文", "source_rel_path": "a.docx"}) + "\n", None,
     "# AI検索用文書\n\n旧形式のrag.md本文（アンカー無し）\n", None, "rag_md_no_anchors"),
    ("".join(json.dumps({"chunk_id": f"rc{i}", "source_rel_path": "a.docx"}) + "\n" for i in range(5)),
     [(f"rc{i}", f"本文{i}") for i in range(5)], None, 2, "too_many_rows"),
], ids=["invalid_json", "rag_md_missing", "legacy_no_anchors", "too_many_rows"])
def test_index_world_reports_rag_degraded_and_falls_back(monkeypatch, tmp_path, jsonl, md_chunks, md_raw, max_rows, reason):
    docs = [_doc("a.docx", md_path=str(tmp_path / "a.docx.md"))]
    derived, bulk = _rag_world(monkeypatch, tmp_path, docs)
    (derived / "a.docx.rag_chunks.jsonl").write_text(jsonl, encoding="utf-8")
    if md_chunks is not None:
        _write_rag_md(derived / "a.docx.rag.md", *md_chunks)
    if md_raw is not None:
        (derived / "a.docx.rag.md").write_text(md_raw, encoding="utf-8")
    if max_rows is not None:
        monkeypatch.setattr(es_rag_chunks, "_RAG_CHUNKS_MAX_ROWS", max_rows)
    r = build.index_world("w", row=offline_row("w"))
    assert r["indexed"] == 1                                       # 文書自体は legacy へ縮退して残る
    assert r["rag_degraded"] == 1
    assert r["rag_degraded_docs"] == [{"doc": "a.docx", "reason": reason}]
    assert bulk.bodies[0]["text"] == "legacy fallback body"
    assert "chunk_id" not in bulk.bodies[0] and bulk.bodies[0]["line"] == 1
