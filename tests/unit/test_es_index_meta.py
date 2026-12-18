"""ES チャンクの来歴メタ搬送・索引ソース選択・再索引判定（`needs_reindex`）・bulk バッチ化・
埋め込みキャッシュの単体テスト（実 ES 不要・外部境界 `_req` と embed API だけ差し替える）。
"""
from __future__ import annotations

import json
import urllib.error
from array import array
from pathlib import Path

import pytest

import _fresh_import as FI   # noqa: E402   # import-time 固定 env 定数の実プロセス検証
from sherpa import corpus_docs, doc_text, scope_sel, worlds as sherpa_worlds, embeddings, es_publish; from sherpa.es import base as es_base, build, indices, freshness as es_freshness, embed_fill, embed_cache, embed_keep, search, doc_chunks as es_doc_chunks, rag_chunks as es_rag_chunks, bulk as es_bulk, doc_replace, row_groups; from sherpa.ingest import importance; from sherpa.ingest.analyzers import registry
from sherpa.ingest import text_kind
from tests._replace_row import offline_row


@pytest.fixture(autouse=True)
def _path_rules_without_db(monkeypatch):
    """管理者の優先・除外は「設定なし」を env で渡す（この設定の読み取りが DB の読み取り回数と、読めなかった後の待ち時間に混ざらないようにする）。"""
    monkeypatch.setenv("SHERPA_MCP_PATH_RULES", "{}")


_F32_013 = [42, 85, 127]   # ES へ送る値は [0.1, 0.2, 0.3] を最大の絶対値で割って 127 倍した整数


class _Bulk:
    """`_req` の差し替え。bulk 送信だけを記録する。"""

    def __init__(self):
        self.payloads: list[str] = []
        self.paths: list[str] = []

    def req(self, method, path, body=None, **kw):
        if isinstance(path, str) and "_bulk" in path:
            self.payloads.append(body)
            self.paths.append(path)
        return {}

    @property
    def bodies(self) -> list[dict]:
        return [json.loads(ln) for p in self.payloads
                for i, ln in enumerate(p.strip().split("\n")) if i % 2 == 1]

    def of(self, doc_id: str) -> list[dict]:
        return [b for b in self.bodies if b["doc_id"] == doc_id]


def _index_env(monkeypatch, docs=(), *, read=None, ec=None, tmp_path=None) -> _Bulk:
    """`index_world` を ES・embed 無しで走らせる共通土台。`ec` を渡すと埋め込み設定済み
    （実キャッシュ機構は `tmp_path` 配下を使い、`embeddings.embed` はテスト側で差し替える）。"""
    docs = list(docs)
    monkeypatch.setattr(corpus_docs, "world_documents", lambda w, **kw: docs)
    monkeypatch.setattr(doc_text, "read_world_doc_text", read or (lambda w, d: "本文1\n本文2"))
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(es_publish, "delete_world", lambda w: True)
    monkeypatch.setattr(build, "_drop_stale_physicals", lambda w, **k: True)
    monkeypatch.setattr(indices, "ensure_index", lambda w, dim=None, emeta=None: True)
    if ec is None:
        monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: None)
    else:
        monkeypatch.setattr(sherpa_worlds, "derived_dir", lambda w: tmp_path / w)
        monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: ec)
        monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)
    bulk = _Bulk()
    monkeypatch.setattr(es_base, "_req", bulk.req)
    return bulk


_EC = {"provider": "p", "model": "m", "dim": 3}


def _doc(name, **kw):
    return {"name": name, "md_path": None, "top_scope": "t", **kw}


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


_NEIGHBOR_KEYS = ("previous_chunk_id", "next_chunk_id", "parent_id", "logical_record_id", "section_path")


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


def test_replace_document_for_source_deletes_leftover_chunks_and_adds_none(monkeypatch, tmp_path):
    from _es_doc_fake import CONTENT_SIG, DocEs, patch_env
    es = DocEs(docs={"a.cbl#1": {"doc_id": "a.cbl", "text": "古い"}, "b.md#1": {"doc_id": "b.md", "text": "ほか"}})
    patch_env(monkeypatch, tmp_path, es, None, branch="source")
    r = doc_replace.replace_documents("w", [("a.cbl", tmp_path / "a.cbl")], content_sig=CONTENT_SIG, row=offline_row("w"))
    assert "error" not in r and r["chunks"] == 0 and r["deleted"] == 1 and r["doc_count"] == 1
    assert es.visible("a.cbl") == set() and es.visible("b.md") == {"b.md#1"}


@pytest.mark.parametrize("branch,text,expect_embed_calls", [
    ("source", "コード本文", False),    # 純コード world は embed 対象 0 件でも素性を書く
    ("office", "資料本文", True),       # 埋め込みが全部失敗しても素性を書く（ベクトル無しで入れ、後で足す）
], ids=["pure_code_world", "all_embeds_fail"])
def test_embed_features_recorded_even_when_embedding_fails(monkeypatch, branch, text, expect_embed_calls):
    docs = [_doc("a.cbl" if branch == "source" else "設計.md", branch=branch)]
    bulk = _index_env(monkeypatch, docs, read=lambda w, d: text)
    monkeypatch.setattr(es_freshness, "_arms_config_sig", lambda: "sig-A")
    ec = {"provider": "openai", "model": "text-embedding-3-small", "dim": 1536}
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: ec)
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)
    monkeypatch.setattr(sherpa_worlds, "semantic_dir", lambda w: Path(es_publish.__file__).parent / "_unused")
    calls = []

    def fake_fill(world, texts, ec_, guard=None, **kw):
        calls.append(texts)
        return [None] * len(texts), 0, 0

    monkeypatch.setattr(embed_fill, "_embed_fill", fake_fill)
    monkeypatch.setattr(embed_cache, "_live_keys_reset", lambda w: None)
    monkeypatch.setattr(embed_cache, "_live_keys_add", lambda w, keys: None)
    monkeypatch.setattr(embed_cache, "_prune_embed_cache", lambda w, valid_keys=None, **k: None)
    monkeypatch.setattr(embed_cache, "_embed_cache_lookup_batch", lambda w, keys, dim: {})
    store: dict = {}

    def fake_ensure_index(w, dim=None, emeta=None):
        store.clear()
        store.update(emeta or {})
        return True

    monkeypatch.setattr(indices, "ensure_index", fake_ensure_index)
    monkeypatch.setattr(es_freshness, "_confirm_content_sig",
                        lambda w, sig, idx=None, **kw: store.__setitem__("content_sig", sig) if sig else None)
    r = build.index_world("w", content_sig="c1", row=offline_row("w"))
    assert r.get("error") is None
    assert bool(calls) is expect_embed_calls
    assert store["embed_provider"] == "openai" and store["dim"] == 1536
    if expect_embed_calls:
        assert r["vectors_missing"] == 1 and r["embed_degraded"] is True and r["vectors"] is False
        assert [b["vector_status"] for b in bulk.bodies] == ["missing"]
    monkeypatch.setattr(indices, "_index_meta", lambda w: dict(store))
    monkeypatch.setattr(indices, "count", lambda w: 1)
    monkeypatch.setattr(indices, "_index_kind", lambda w: "alias")
    assert es_freshness.needs_reindex("w", "c1") is False           # ベクトル無しのチャンクがあることは作り直しの理由にしない


# ---- EMBED-3: doc 単位ストリーミング化（メモリ有界性・一様 degrade・再開性） ----

def _embed3_world(monkeypatch, tmp_path, n_docs: int, flush_chunks: int) -> _Bulk:
    monkeypatch.setattr(embed_fill, "_EMBED_FLUSH_CHUNKS", flush_chunks)
    docs = [_doc(f"d{i}.md", branch="office") for i in range(n_docs)]
    return _index_env(monkeypatch, docs, read=lambda w, d: f"本文{d['name']}", ec=_EC, tmp_path=tmp_path)


def test_index_world_embed_calls_bounded_by_flush_size_not_world_total(monkeypatch, tmp_path):
    _embed3_world(monkeypatch, tmp_path, n_docs=23, flush_chunks=5)
    call_sizes = []

    def fake_embed(texts, ec, **kw):
        call_sizes.append(sum(t not in embed_keep.REF_TEXTS for t in texts))   # 宛先の確かめの決まった文は数えない
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(embeddings, "embed", fake_embed)
    assert build.index_world("w", row=offline_row("w")).get("error") is None
    assert call_sizes and max(call_sizes) <= 5
    assert sum(call_sizes) == 23


def test_index_world_records_embedding_wall_and_api_metrics(monkeypatch, tmp_path):
    _embed3_world(monkeypatch, tmp_path, n_docs=2, flush_chunks=5)

    def fake_embed(texts, ec, **kw):
        kw["metrics"].update({"api_calls": 2, "api_cumulative_ms": 12.4,
                              "input_tokens": 17})
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(embeddings, "embed", fake_embed)
    r = build.index_world("w", row=offline_row("w"))

    metrics = r["embed_metrics"]
    assert metrics["bundle_count"] == 2 and metrics["distinct_inputs"] == 2
    assert metrics["new"] == 2 and metrics["new_input_tokens"] == 17
    assert metrics["api_calls"] == 2 and metrics["api_cumulative_ms"] == 12
    assert sum(metrics["wall_ms"][key] for key in ("api_wait", "cache_lookup", "other")) == metrics["wall_ms"]["total"]
    assert metrics["wall_ms"]["total"] == r["embed_elapsed_ms"]
    assert metrics["reused"]["unavailable_reason"] == "embed_cache_does_not_store_source_path"


def test_embed_fill_bundle_count_adds_inputs_not_calls(monkeypatch):
    monkeypatch.setattr(embed_cache, "_embed_cache_lookup_batch", lambda world, keys, dim, **kw: {})
    monkeypatch.setattr(embed_cache, "_embed_cache_write_batch", lambda world, new_map, q_map: None)
    monkeypatch.setattr(embeddings, "embed",
                        lambda texts, ec, **kw: [[0.1, 0.2, 0.3] for _ in texts])
    metrics: dict = {}
    embed_fill._embed_fill("w", ["a", "b"], _EC, metrics=metrics)
    assert metrics["bundle_count"] == 2
    embed_fill._embed_fill("w", ["c"], _EC, metrics=metrics)
    assert metrics["bundle_count"] == 3


def test_index_world_embed_partial_failure_marks_only_the_failed_group_missing(monkeypatch, tmp_path):
    bulk = _embed3_world(monkeypatch, tmp_path, n_docs=8, flush_chunks=3)
    call_n = {"n": 0}

    def fake_embed(texts, ec, **kw):
        call_n["n"] += 1
        return None if call_n["n"] == 2 else [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(embeddings, "embed", fake_embed)
    r = build.index_world("w", row=offline_row("w"))
    assert r.get("error") is None and r["vectors"] is True and "embed_degraded" not in r
    assert len(bulk.bodies) == 8
    missing = [b for b in bulk.bodies if b.get("vector_status") == "missing"]
    assert len(missing) == r["vectors_missing"] == 3             # 失敗したまとまり（3 件）だけ
    assert all("embedding" not in b for b in missing)
    assert all(b.get("embedding") == _F32_013 for b in bulk.bodies if b.get("vector_status") != "missing")


def test_index_world_resumes_embed_cache_across_failed_and_retried_runs(monkeypatch, tmp_path):
    _embed3_world(monkeypatch, tmp_path, n_docs=8, flush_chunks=3)
    seen: list = []
    fail_second = {"on": True}

    def fake_embed(texts, ec, **kw):
        seen.append(list(texts))
        if fail_second["on"] and len(seen) == 2:
            return None
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(embeddings, "embed", fake_embed)
    assert build.index_world("w", row=offline_row("w"))["vectors_missing"] == 3
    fail_second["on"] = False
    seen.clear()
    r = build.index_world("w", row=offline_row("w"))
    assert r["vectors"] is True and "vectors_missing" not in r
    assert sum(len(t) for t in seen) == 3                        # 1 回目に成功したまとまり分はキャッシュヒット


def test_embed_guard_stops_calling_the_destination_after_consecutive_failures(monkeypatch, tmp_path):
    """送り先が全く使えないとき、まとまりごとに再送を使い切る時間を払い続けない。残りは問い合わせずベクトル無しで入れる。"""
    bulk = _embed3_world(monkeypatch, tmp_path, n_docs=30, flush_chunks=3)
    calls = []

    def fake_embed(texts, ec, **kw):
        calls.append(len(texts))
        return None

    monkeypatch.setattr(embeddings, "embed", fake_embed)
    r = build.index_world("w", row=offline_row("w"))
    assert r.get("error") is None and r["embed_degraded"] is True and r["vectors_missing"] == 30
    assert len(calls) == embed_fill._EMBED_GIVE_UP_AFTER
    assert len(bulk.bodies) == 30


# ---- kill-switch（SHERPA_DISABLE_EMBED）・クラウド選択・system_settings スナップショット ----

def _boom_get_system_settings():
    raise AssertionError("SHERPA_DISABLE_EMBED 有効時に system_settings を読んではいけない")


def test_disable_embed_never_reads_system_settings(monkeypatch):
    monkeypatch.setenv("SHERPA_DISABLE_EMBED", "1")
    monkeypatch.setattr("sherpa.store.get_system_settings", _boom_get_system_settings)
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(corpus_docs, "world_documents", lambda w, **kw: [])
    monkeypatch.setattr(indices, "ensure_index", lambda w, dim=None, emeta=None: True)
    monkeypatch.setattr(es_base, "_req", lambda *a, **k: {"hits": {"hits": []}})
    assert build.index_world("w", row=offline_row("w")).get("error") is None
    assert search.search("w", "query", scope_paths=scope_sel.ALL) == ([], "embedding_not_configured")
    assert search.search_knn_only("w", "query", scope_paths=scope_sel.ALL) == ([], "embedding_not_configured")


def test_index_world_fails_before_delete_when_cloud_selected_but_unavailable(monkeypatch):
    monkeypatch.setattr(es_base, "available", lambda: True)
    delete_calls = []
    monkeypatch.setattr(es_publish, "delete_world", lambda w: delete_calls.append(w) or True)
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: None)
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: True); r = build.index_world("w", row=offline_row("w"))
    assert {key: r[key] for key in ("available", "indexed", "chunks", "error")} == {
        "available": True, "indexed": 0, "chunks": 0, "error": "embedding_cloud_unavailable"}
    assert r["embed_metrics"] == {
        "available": False, "unavailable_reason": "embedding_cloud_unavailable"}
    assert delete_calls == []


def test_index_world_does_not_abort_when_real_embed_call_fails_with_cloud_selected(monkeypatch, tmp_path):
    """設定の段階で解決できたクラウドの埋め込みが実際に失敗しても、資料フォルダ全体は打ち切らない（全部ベクトル無しで入れる）。"""
    bulk = _index_env(monkeypatch, [_doc("a.md", branch="office")], read=lambda w, d: "本文", ec=_EC, tmp_path=tmp_path)
    monkeypatch.setattr(embeddings, "embed", lambda texts, ec, **kw: None)
    r = build.index_world("w", row=offline_row("w"))
    assert r.get("error") is None and r["vectors_missing"] == 1 and r["embed_degraded"] is True
    assert [b["vector_status"] for b in bulk.bodies] == ["missing"]


def test_index_world_still_graceful_when_embed_fails_and_cloud_never_selected(monkeypatch, tmp_path):
    bulk = _index_env(monkeypatch, [_doc("a.md", branch="office")], read=lambda w, d: "本文", ec=_EC, tmp_path=tmp_path)
    delete_calls = []
    monkeypatch.setattr(es_publish, "delete_world", lambda w: delete_calls.append(w) or True)
    monkeypatch.setattr(embeddings, "embed", lambda texts, ec, **kw: None)
    assert build.index_world("w", row=offline_row("w")).get("error") is None
    assert delete_calls == []                                    # 古い索引は消さず、新しい物理索引へ入れて付け替える
    assert len(bulk.bodies) == 1


def test_search_knn_only_distinguishes_cloud_unavailable_from_not_configured(monkeypatch):
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: None)
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: True)
    assert search.search_knn_only("w", "query", scope_paths=scope_sel.ALL) == ([], "embedding_cloud_unavailable")
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)
    assert search.search_knn_only("w", "query", scope_paths=scope_sel.ALL) == ([], "embedding_not_configured")


def test_search_knn_only_reacts_to_embed_algo_mismatch(monkeypatch):
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: {
        "provider": "openai", "model": "m", "dim": 3})
    monkeypatch.setattr(indices, "_index_meta_read", lambda w, idx=None: ({
        "embed_provider": "openai", "embed_model": "m", "dim": 3,
        "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID, "quant": embeddings.ES_VECTOR_QUANT}, False))
    monkeypatch.setattr(embeddings, "embed", lambda qs, ec, world=None, **kw: [[0.1, 0.2, 0.3]])
    monkeypatch.setattr(es_base, "_req", lambda *a, **k: {"hits": {"hits": []}})
    assert search.search_knn_only("w", "query", scope_paths=scope_sel.ALL)[1] is None
    monkeypatch.setattr(indices, "_index_meta_read", lambda w, idx=None: ({
        "embed_provider": "openai", "embed_model": "m", "dim": 3, "embed_algo": "old-algo-v0"}, False))
    assert search.search_knn_only("w", "query", scope_paths=scope_sel.ALL) == ([], "vector_feature_mismatch")


@pytest.mark.parametrize("call", [
    lambda: search.search_knn_only("w", "query", scope_paths=scope_sel.ALL)[1],
    lambda: search.search("w", "query", scope_paths=scope_sel.ALL)[1],
    lambda: build.index_world("w", row=offline_row("w"))["error"],
], ids=["search_knn_only", "search", "index_world"])
def test_one_system_settings_snapshot_shared_by_cfg_and_cloud_check(monkeypatch, call):
    """`store.get_system_settings()` は 1 回だけ読み、`cfg()` と `cloud_selected_but_unavailable()` へ
    同じオブジェクトを渡す（別々に読むと admin 更新で判定が食い違いうる）。"""
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(es_base, "_req", lambda *a, **k: {"hits": {"hits": []}})
    sentinel = {"cloud_provider": "openai"}
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    read_calls = []

    def _spy():
        read_calls.append(1)
        return sentinel

    monkeypatch.setattr("sherpa.store.get_system_settings", _spy)
    seen = []

    def _fake_cfg(settings=None, *, system_settings=None, **_):
        seen.append(system_settings)
        return None

    def _fake_unavailable(system_settings=None):
        seen.append(system_settings)
        return True

    monkeypatch.setattr(embeddings, "cfg", _fake_cfg)
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", _fake_unavailable)
    assert call() == "embedding_cloud_unavailable"
    assert read_calls == [1]
    assert seen and all(s is sentinel for s in seen)


# ---- search: hybrid / 素性不一致 ----

_HYBRID_META = {"embed_provider": "openai", "embed_model": "m", "dim": 3}


def test_search_hybrid_failure_with_bm25_success_is_hybrid_query_failed(monkeypatch):
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: dict(
        provider="openai", model="m", dim=3))
    monkeypatch.setattr(embeddings, "embed", lambda texts, ec, **kw: [[0.1, 0.2, 0.3]])
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)

    def _fake_req(method, path, body=None, **kw):
        if method == "GET" and path.endswith("/_mapping"):
            return {"idx": {"mappings": {"_meta": {
                **_HYBRID_META, "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID, "quant": embeddings.ES_VECTOR_QUANT}}}}
        if method == "POST" and path.endswith("/_search"):
            inner = (body or {}).get("query", {})
            if "knn" in inner:                          # hybrid の kNN 側のリクエスト
                raise RuntimeError("hybrid query failed (dimension mismatch etc.)")
            return {"hits": {"hits": [{"_source": {"doc_id": "a.md", "line": 1, "text": "hit"}, "_score": 1.0}]}}
        return {}

    monkeypatch.setattr(es_base, "_req", _fake_req)
    hits, reason = search.search("w", "query", scope_paths=scope_sel.ALL)
    assert reason == "hybrid_query_failed"
    assert hits and hits[0]["doc_id"] == "a.md"


def _mismatch_search_env(monkeypatch, *, meta, bm25_fails=False):
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(embeddings, "cfg",
                        lambda settings=None, **kw: {"provider": "openai", "model": "m", "dim": 3})
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)
    embed_calls = []

    def _embed(texts, ec, **kw):
        embed_calls.append(texts)
        raise AssertionError("query embedding must not be called on feature mismatch")
    monkeypatch.setattr(embeddings, "embed", _embed)

    def _fake_req(method, path, body=None, **kw):
        if method == "GET" and path.endswith("/_mapping"):
            return {"idx": {"mappings": {"_meta": meta}}}
        if method == "POST" and path.endswith("/_search"):
            if bm25_fails:
                raise urllib.error.URLError("bm25 failed")
            return {"hits": {"hits": [{"_source": {"doc_id": "a.md", "line": 1, "text": "hit"}, "_score": 1.0}]}}
        return {}
    monkeypatch.setattr(es_base, "_req", _fake_req)
    return embed_calls


@pytest.mark.parametrize("meta", [
    {"embed_provider": "azure", "embed_model": "m", "dim": 3},
    {"embed_provider": "openai", "embed_model": "m2", "dim": 3},
    {"embed_provider": "openai", "embed_model": "m", "dim": 1536},
    {},
])
def test_search_vector_feature_mismatch_reports_reason_keeps_bm25_and_skips_embed(monkeypatch, meta):
    embed_calls = _mismatch_search_env(monkeypatch, meta=meta)
    hits, reason = search.search("w", "query", scope_paths=scope_sel.ALL)
    assert reason == "vector_feature_mismatch"
    assert hits and hits[0]["doc_id"] == "a.md"
    assert embed_calls == []


def test_search_vector_false_never_reports_feature_mismatch(monkeypatch):
    embed_calls = _mismatch_search_env(monkeypatch, meta={"embed_provider": "azure", "embed_model": "m", "dim": 3})
    monkeypatch.setattr(embeddings, "cfg",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("cfg must not be called")))
    hits, reason = search.search("w", "query", vector=False, scope_paths=scope_sel.ALL)
    assert reason is None and hits and embed_calls == []


def test_search_embedding_unresolved_keeps_existing_reason_not_mismatch(monkeypatch):
    _mismatch_search_env(monkeypatch, meta={"embed_provider": "azure", "embed_model": "m", "dim": 3})
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: None)
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: True)
    assert search.search("w", "query", scope_paths=scope_sel.ALL)[1] == "embedding_cloud_unavailable"
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)
    assert search.search("w", "query", scope_paths=scope_sel.ALL)[1] == "embedding_not_configured"


def test_search_feature_mismatch_with_bm25_failure_prefers_es_query_failed(monkeypatch):
    _mismatch_search_env(monkeypatch, meta={"embed_provider": "openai", "embed_model": "m", "dim": 8},
                         bm25_fails=True)
    assert search.search("w", "query", scope_paths=scope_sel.ALL) == ([], "es_query_failed")


def test_degrade_vocabulary_includes_new_reasons():
    from sherpa.parts.read import fused_search
    assert "vector_feature_mismatch" in fused_search.DEGRADE_REASONS
    assert "hybrid_query_failed" in fused_search.DEGRADE_REASONS


@pytest.mark.parametrize("weight", [0.5, 0.8])
def test_search_hybrid_rrf_weight_follows_hybrid_weight(monkeypatch, weight):
    """BM25 だけの文書と kNN だけの文書が同順位のとき、重みの大きい側が上に来る（0.5＝対等）。"""
    monkeypatch.setattr(search, "_HYBRID_WEIGHT", weight)
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(indices, "_index_meta_read", lambda w, idx=None: ({
        **_HYBRID_META, "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID, "quant": embeddings.ES_VECTOR_QUANT}, False))
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: dict(
        provider="openai", model="m", dim=3))
    monkeypatch.setattr(embeddings, "embed", lambda qs, ec, world=None, **kw: [[0.1, 0.2, 0.3]])

    def hit(i):
        return {"_id": i, "_source": {"doc_id": f"{i}.md", "text": "t"}, "_score": 1.0}

    def fake_req(method, path, body=None, **kw):
        inner = body["query"]
        return {"hits": {"hits": [hit("v" if "knn" in inner else "k")]}}

    monkeypatch.setattr(es_base, "_req", fake_req)
    hits, reason = search.search("w", "query", scope_paths=scope_sel.ALL)
    assert reason is None
    if weight == 0.5:
        assert hits[0]["score"] == hits[1]["score"]
    else:
        assert [h["doc_id"] for h in hits] == ["k.md", "v.md"] and hits[0]["score"] > hits[1]["score"]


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
    monkeypatch.setattr(es_freshness, "_human_md_config_sig", lambda world: None)
    monkeypatch.setattr(es_freshness, "_analyzer_config_sig", lambda: "acfg-A")
    monkeypatch.setattr(es_doc_chunks, "_CHUNK_LINES", 40)


def _full_meta(**over) -> dict:
    meta = {"content_sig": "c1", "mapping_version": es_freshness.ES_MAPPING_VERSION,
            "arms_sig": "sig-A", "analyzer_config_sig": "acfg-A", "source_excluded": True}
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


# ---- bulk 途中失敗の後始末（作りかけの物理索引だけを捨てる） ----

def test_discard_building_deletes_only_the_physical_index_in_progress(monkeypatch):
    sent = []
    monkeypatch.setattr(es_base, "_req", lambda method, path, body=None, **kw: sent.append((method, path)) or {})
    indices._building["w"] = es_base._index("w") + "-g123"
    build._discard_building("w")
    assert [x for x in sent if x[0] == "DELETE"] == [("DELETE", "/" + es_base._index("w") + "-g123")]
    build._discard_building("w")                               # 2 回目は何もしない
    assert len([x for x in sent if x[0] == "DELETE"]) == 1


def test_discard_building_never_touches_the_alias_name_and_swallows_errors(monkeypatch):
    called = []
    monkeypatch.setattr(es_base, "_req", lambda *a, **k: called.append(a) or {})
    indices._building["w"] = es_base._index("w")                # 差し替えで物理索引を作っていない場合
    build._discard_building("w")
    assert called == []

    def boom(*a, **k):
        raise RuntimeError("es down")

    monkeypatch.setattr(es_base, "_req", boom)
    indices._building["w"] = es_base._index("w") + "-g1"
    build._discard_building("w")                               # 例外を漏らさない


def test_content_sig_written_only_after_all_batches_succeed(monkeypatch):
    _index_env(monkeypatch)
    emeta_at_create = {}

    def fake_ensure_index(w, dim=None, emeta=None):
        emeta_at_create.update(emeta or {})
        return True

    monkeypatch.setattr(indices, "ensure_index", fake_ensure_index)
    confirmed = []
    monkeypatch.setattr(es_freshness, "_confirm_content_sig", lambda w, sig, idx=None, **kw: confirmed.append(sig))
    build.index_world("w", content_sig="c1", row=offline_row("w"))
    assert "content_sig" not in emeta_at_create
    assert confirmed == ["c1"]


def test_content_sig_not_confirmed_when_a_batch_fails(monkeypatch):
    _index_env(monkeypatch, [_doc("a.md", branch="office")], read=lambda w, d: "本文")
    confirmed = []
    monkeypatch.setattr(es_freshness, "_confirm_content_sig", lambda w, sig, idx=None, **kw: confirmed.append(sig))

    def boom(method, path, body=None, ndjson=False):
        raise RuntimeError("bulk down")

    monkeypatch.setattr(es_base, "_req", boom)
    assert build.index_world("w", content_sig="c1", row=offline_row("w")).get("error") == "bulk_failed"
    assert confirmed == []


def test_bulk_exception_is_logged_once_with_type_and_short_message(monkeypatch, caplog):
    _multi_chunk_world(monkeypatch, 3)
    monkeypatch.setattr(es_publish, "delete_world", lambda w: True)
    monkeypatch.setattr(build, "_discard_building", lambda w: None)

    def fake_req(method, path, body=None, **kw):
        if isinstance(path, str) and "_bulk" in path:
            raise ConnectionError("connection refused\n" + "x" * 1000)
        return {}

    monkeypatch.setattr(es_base, "_req", fake_req)
    with caplog.at_level("WARNING", logger="sherpa"):
        assert build.index_world("w", row=offline_row("w")).get("error") == "bulk_failed"
    lines = [r for r in caplog.records if "ES への登録に失敗しました" in r.getMessage()]
    assert len(lines) == 1 and lines[0].exc_info is None
    msg = lines[0].getMessage()
    assert "ConnectionError" in msg and "connection refused" in msg and "\n" not in msg and len(msg) < 400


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


# ---- import-time 定数（実プロセスを新規に起こして検証） ----

def _import_all_constants_script() -> str:
    return (
        "import json\n"
        "from sherpa import embeddings; from sherpa.es import base, bulk, doc_chunks, rag_chunks, search\n"
        "captured = {}\n"
        "def fake_req(method, path, body=None, **kw):\n"
        "    captured['body'] = captured.get('body') if path.startswith('/_alias/') else body\n"
        "    return {'hits': {'hits': []}}\n"
        "base._req = fake_req\n"
        "base.available = lambda: True\n"
        "embeddings.cfg = lambda settings=None, **kw: None\n"
        "out = {\n"
        "    '_CHUNK_LINES': doc_chunks._CHUNK_LINES,\n"
        "    '_HYBRID_WEIGHT': search._HYBRID_WEIGHT,\n"
        "    '_ES_SEARCH_K_MAX': search._ES_SEARCH_K_MAX,\n"
        "    '_RAG_CHUNKS_MAX_ROWS': rag_chunks._RAG_CHUNKS_MAX_ROWS,\n"
        "    '_RAG_CHUNKS_LINE_CAP_BYTES': rag_chunks._RAG_CHUNKS_LINE_CAP_BYTES,\n"
        "    '_RAG_MD_FILE_CAP_BYTES': rag_chunks._RAG_MD_FILE_CAP_BYTES,\n"
        "    '_RAG_CHUNK_SEARCH_TEXT_MAX_CHARS': rag_chunks._RAG_CHUNK_SEARCH_TEXT_MAX_CHARS,\n"
        "    '_ES_BULK_BATCH_MAX_DOCS': bulk._ES_BULK_BATCH_MAX_DOCS,\n"
        "    '_ES_BULK_BATCH_MAX_BYTES': bulk._ES_BULK_BATCH_MAX_BYTES,\n"
        "}\n"
        "search.search('w', 'query', scope_paths=__import__('sherpa.scope_sel', fromlist=['ALL']).ALL, k=999)\n"
        "out['size_default_k'] = captured['body']['size']\n"
        "for _req_k, _ceil in ((45, 1000), (67, 1000), (90, 1000), (2000, 1000)):\n"
        "    search.search('w', 'query', scope_paths=__import__('sherpa.scope_sel', fromlist=['ALL']).ALL, k=_req_k, k_ceiling=_ceil)\n"
        "    out[f'size_k{_req_k}_ceiling{_ceil}'] = captured['body']['size']\n"
        "print(json.dumps(out))\n"
    )


def test_env_constants_fresh_import_all_unset_is_default():
    out = json.loads(FI.run_script(_import_all_constants_script(), env={}).splitlines()[-1])
    assert out["_CHUNK_LINES"] == 40
    assert out["_HYBRID_WEIGHT"] == 0.5
    assert out["_ES_SEARCH_K_MAX"] == 50
    assert out["_RAG_CHUNKS_MAX_ROWS"] == 200000
    assert out["_RAG_CHUNKS_LINE_CAP_BYTES"] == 1024 * 1024
    assert out["_RAG_MD_FILE_CAP_BYTES"] == 256 * 1024 * 1024
    assert out["_RAG_CHUNK_SEARCH_TEXT_MAX_CHARS"] == 20000
    assert out["_ES_BULK_BATCH_MAX_DOCS"] == 2000
    assert out["_ES_BULK_BATCH_MAX_BYTES"] == 8 * 1024 * 1024
    assert out["size_default_k"] == 50                       # k=999 は既定の床へクランプ
    assert out["size_k45_ceiling1000"] == 45                  # k_ceiling があれば床を迂回する
    assert out["size_k67_ceiling1000"] == 67
    assert out["size_k90_ceiling1000"] == 90
    assert out["size_k2000_ceiling1000"] == 1000             # k_ceiling 自体でクランプ


# ---- bulk バッチ化 ----

def _pairs(batches) -> int:
    return [len(b.strip().split("\n")) // 2 for b in batches]


def test_bulk_batches_splits_by_doc_count(monkeypatch):
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_DOCS", 2)
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_BYTES", 10 * 1024 * 1024)
    ids = [f"id{i}" for i in range(5)]
    batches = es_bulk._bulk_batches(ids, [{"doc_id": "d", "text": f"t{i}"} for i in range(5)], {})
    assert _pairs(batches) == [2, 2, 1]
    seen_ids = []
    for b in batches:
        lines = b.strip().split("\n")
        seen_ids.extend(json.loads(lines[i])["index"]["_id"] for i in range(0, len(lines), 2))
    assert seen_ids == ids


def test_bulk_batches_splits_by_byte_size(monkeypatch):
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_DOCS", 1000)
    ids = [f"id{i}" for i in range(4)]
    bodies = [{"doc_id": "d", "text": "x" * 80} for _ in range(4)]
    pair_bytes = (len(json.dumps({"index": {"_id": ids[0]}}).encode("utf-8"))
                  + len(json.dumps(bodies[0], ensure_ascii=False).encode("utf-8")) + 2)
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_BYTES", pair_bytes * 2)
    assert _pairs(es_bulk._bulk_batches(ids, bodies, {})) == [2, 2]


def test_bulk_batches_oversized_single_chunk_gets_own_batch(monkeypatch):
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_DOCS", 1000)
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_BYTES", 50)
    batches = es_bulk._bulk_batches(["a", "b"], [{"doc_id": "d", "text": "x" * 500},
                                                   {"doc_id": "d", "text": "y" * 500}], {})
    assert _pairs(batches) == [1, 1]


def test_bulk_batches_applies_embedding_from_vec_by_idx(monkeypatch):
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_DOCS", 1000)
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_BYTES", 10 * 1024 * 1024)
    batches = es_bulk._bulk_batches(["a", "b"], [{"doc_id": "d", "text": "t1"}, {"doc_id": "d", "text": "t2"}],
                                     {0: [0.1, 0.2]})
    docs = [json.loads(ln) for b in batches for i, ln in enumerate(b.strip().split("\n")) if i % 2 == 1]
    assert docs[0].get("embedding") == [64, 127] and "embedding" not in docs[1]


def _multi_chunk_world(monkeypatch, n: int):
    _index_env(monkeypatch, [_doc(f"d{i}.md") for i in range(n)], read=lambda w, d: "本文1行のみ")
    monkeypatch.setattr(es_bulk, "_ES_BULK_BATCH_MAX_DOCS", 1)


def test_index_world_sends_multiple_bulk_batches_refresh_only_last(monkeypatch):
    _multi_chunk_world(monkeypatch, 3)
    calls = []

    def fake_req(method, path, body=None, **kw):
        if "_bulk" in str(path):
            calls.append((path, body))
        return {}

    monkeypatch.setattr(es_base, "_req", fake_req)
    r = build.index_world("w", row=offline_row("w"))
    assert r["indexed"] == 3 and r["chunks"] == 3 and r.get("error") is None
    assert [p.endswith("?refresh=true") for p, _ in calls] == [False, False, True]
    assert all(len(body.strip().split("\n")) == 2 for _, body in calls)


def test_index_world_bulk_in_parallel_and_refresh_after_all_in_flight(monkeypatch):
    import threading
    import time

    _multi_chunk_world(monkeypatch, 6)
    lock = threading.Lock()
    state = {"now": 0, "peak": 0, "done": 0, "done_at_refresh": None, "timeouts": set()}

    def fake_req(method, path, body=None, **kw):
        if "_bulk" not in str(path):
            return {}
        state["timeouts"].add(kw.get("timeout"))
        refresh = str(path).endswith("?refresh=true")
        with lock:
            if refresh:
                state["done_at_refresh"] = state["done"]
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        time.sleep(0.05)
        with lock:
            state["now"] -= 1
            state["done"] += 1
        return {}

    monkeypatch.setattr(es_base, "_req", fake_req)
    r = build.index_world("w", row=offline_row("w"))
    assert r["chunks"] == 6 and r.get("error") is None
    assert state["peak"] > 1                      # 直列に戻っていない
    assert state["done_at_refresh"] == 5          # refresh 付きは、先に出した 5 本が全部終わってから
    assert state["timeouts"] == {es_base._TIMEOUT * es_bulk._ES_BULK_PARALLEL}   # 同時に送る分だけ待ちの上限を延ばす


@pytest.mark.parametrize("failure,error", [("raise", "bulk_failed"), ("item_errors", "bulk_errors")])
def test_index_world_partial_batch_failure_discards_building_index_only(monkeypatch, failure, error):
    _multi_chunk_world(monkeypatch, 3)
    delete_calls = []
    monkeypatch.setattr(es_publish, "delete_world", lambda w: delete_calls.append(w) or True)
    discarded = []
    monkeypatch.setattr(build, "_discard_building", lambda w: discarded.append(w))
    call_n = {"n": 0}

    def fake_req(method, path, body=None, **kw):
        if isinstance(path, str) and "_bulk" in path:
            call_n["n"] += 1
            if call_n["n"] == 2:
                if failure == "raise":
                    raise RuntimeError("network failure mid-batch")
                return {"errors": True}
        return {}

    monkeypatch.setattr(es_base, "_req", fake_req)
    r = build.index_world("w", row=offline_row("w"))
    embed_metrics = r.pop("embed_metrics")
    assert r == {"available": True, "indexed": 0, "chunks": 0, "error": error, "rag_degraded": 0}
    assert embed_metrics["available"] is False
    assert embed_metrics["unavailable_reason"] == "embedding_disabled"
    assert call_n["n"] == 2                                       # 3 バッチ目は送らない
    assert delete_calls == []                                     # 古い索引（エイリアス）は消さない
    assert discarded == ["w"]                                     # 作りかけの物理索引だけ捨てる


def test_index_world_single_batch_default_thresholds_still_refreshes(monkeypatch):
    bulk = _index_env(monkeypatch, [_doc("a.md"), _doc("b.md")], read=lambda w, d: "本文")
    assert build.index_world("w", row=offline_row("w")).get("error") is None
    assert bulk.paths == [f"/{es_base._index('w')}/_bulk?refresh=true"]


# ---- 親返し ----

def test_rag_md_anchor_chunk_id_matches_and_rejects():
    assert es_rag_chunks.rag_md_anchor_chunk_id("<!-- chunk:rag-chunk:abc123 -->") == "rag-chunk:abc123"
    assert es_rag_chunks.rag_md_anchor_chunk_id("本文の行") is None
    assert es_rag_chunks.rag_md_anchor_chunk_id("<!-- chunk:c1 --> 余分な文字") is None
    assert es_rag_chunks.rag_md_anchor_chunk_id("") is None


def test_chunk_ids_for_parent(monkeypatch):
    monkeypatch.setattr(es_base, "available", lambda: True)
    captured = {}

    def fake_req(method, path, body=None, **kw):
        captured.update(method=method, path=path, body=body)
        return {"hits": {"hits": [{"_source": {"chunk_id": "c1"}}, {"_source": {"chunk_id": "c2"}},
                                  {"_source": {}}]}}

    monkeypatch.setattr(es_base, "_req", fake_req)
    assert search.chunk_ids_for_parent("w", "a.docx", ["p1"]) == ["c1", "c2"]
    assert captured["method"] == "POST" and captured["path"].endswith("/_search")
    q = captured["body"]["query"]["bool"]["filter"]
    assert {"term": {"doc_id": "a.docx"}} in q and {"terms": {"parent_id": ["p1"]}} in q


def test_chunk_ids_for_parent_empty_when_unavailable_empty_ids_or_query_failure(monkeypatch):
    monkeypatch.setattr(es_base, "available", lambda: False)
    calls = []
    monkeypatch.setattr(es_base, "_req", lambda *a, **k: calls.append(1) or {})
    assert search.chunk_ids_for_parent("w", "a.docx", ["p1"]) == []
    monkeypatch.setattr(es_base, "available", lambda: True)
    assert search.chunk_ids_for_parent("w", "a.docx", []) == []
    assert search.chunk_ids_for_parent("w", "a.docx", [None, "", 123]) == []
    assert calls == []

    def boom(*a, **k):
        raise RuntimeError("es down")

    monkeypatch.setattr(es_base, "_req", boom)
    assert search.chunk_ids_for_parent("w", "a.docx", ["p1"]) == []


# ===== 埋め込みキャッシュ（SQLite）の剪定: 接続障害の fail-loud と容量回収 =====

def _seed_cache(monkeypatch, tmp_path, world: str, n: int) -> Path:
    monkeypatch.setattr(sherpa_worlds, "semantic_dir", lambda w: tmp_path / w / "semantic")
    monkeypatch.setattr(embed_cache.shutil, "disk_usage", lambda p: type("U", (), {"free": 1024 ** 4})())
    embed_cache._embed_cache_write_batch(world, {f"k{i:05d}": [0.5] * 1536 for i in range(n)})
    assert (p := Path(embed_cache._embed_cache_db_path(world))).exists()
    return p


def test_prune_embed_cache_raises_when_existing_db_cannot_be_opened(monkeypatch, tmp_path):
    import sqlite3
    world = "prune-conn-fail"
    _seed_cache(monkeypatch, tmp_path, world, 3)
    real_connect = sqlite3.connect

    def broken_connect(*a, **k):
        raise sqlite3.OperationalError("unable to open database file")
    monkeypatch.setattr(sqlite3, "connect", broken_connect)
    with pytest.raises(OSError):
        embed_cache._prune_embed_cache(world, {"k00000"})
    monkeypatch.setattr(sqlite3, "connect", real_connect)
    embed_cache._delete_embed_cache(world)                            # DB が無ければ何もしない
    embed_cache._prune_embed_cache(world, {"k00000"})


def test_prune_embed_cache_reclaims_disk_after_mass_delete(monkeypatch, tmp_path):
    p = _seed_cache(monkeypatch, tmp_path, "prune-vacuum", 1000)
    before = p.stat().st_size
    embed_cache._prune_embed_cache("prune-vacuum", {"k00000"})
    assert p.stat().st_size < before / 10
    assert embed_cache._embed_cache_lookup_batch("prune-vacuum", ["k00000", "k00001"], 1536).keys() == {"k00000"}


def test_prune_embed_cache_reclaims_free_pages_left_by_failed_vacuum(monkeypatch, tmp_path):
    import sqlite3
    world = "prune-vacuum-retry"
    p = _seed_cache(monkeypatch, tmp_path, world, 1000)
    before = p.stat().st_size
    real_connect = sqlite3.connect

    class _Conn:
        def __init__(self, inner):
            self._c = inner
        def execute(self, sql, *a):
            if sql.strip().upper() == "VACUUM":
                raise sqlite3.OperationalError("database or disk is full")
            return self._c.execute(sql, *a)
        def __getattr__(self, name):
            return getattr(self._c, name)
        def __enter__(self):
            return self._c.__enter__()
        def __exit__(self, *a):
            return self._c.__exit__(*a)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: _Conn(real_connect(*a, **k)))
    embed_cache._prune_embed_cache(world, {"k00000"})                 # VACUUM 失敗は警告のみ・sync を止めない
    monkeypatch.setattr(sqlite3, "connect", real_connect)
    assert embed_cache._embed_cache_lookup_batch(world, ["k00001"], 1536) == {}
    assert p.stat().st_size >= before * 0.9                        # 未回収のまま
    embed_cache._prune_embed_cache(world, {"k00000"})                 # 次回は削除 0 件でも回収する
    assert p.stat().st_size < before / 10


def test_embed_cache_write_recreates_corrupt_db_file(monkeypatch, tmp_path):
    world = "corrupt-db"
    monkeypatch.setattr(sherpa_worlds, "semantic_dir", lambda w: tmp_path / w / "semantic")
    p = embed_cache._embed_cache_db_path(world)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"this is not a sqlite database, just junk bytes long enough to fail header check")
    assert embed_cache._embed_cache_lookup_batch(world, ["k1"], 4) == {}      # 読取側は miss 扱いで壊れた本体を消さない
    assert p.read_bytes().startswith(b"this is not")
    embed_cache._embed_cache_write_batch(world, {"k1": [0.1, 0.2, 0.3, 0.4]})
    assert embed_cache._embed_cache_lookup_batch(world, ["k1"], 4) == {"k1": array("b", [32, 64, 95, 127])}


def test_embed_cache_write_recreates_page_corrupt_db(monkeypatch, tmp_path):
    world = "corrupt-pages"
    p = _seed_cache(monkeypatch, tmp_path, world, 2000)
    raw = bytearray(p.read_bytes())
    for i in range(4096, len(raw)):
        raw[i] = 0xFF
    p.write_bytes(bytes(raw))
    for f in (p.with_name(p.name + "-wal"), p.with_name(p.name + "-shm")):
        f.unlink(missing_ok=True)
    embed_cache._embed_cache_write_batch(world, {"z1": [0.1] * 1536})
    assert embed_cache._embed_cache_lookup_batch(world, ["z1"], 1536) == {"z1": array("b", [127] * 1536)}


def test_prune_embed_cache_tolerates_valid_keys_missing_from_db(monkeypatch, tmp_path):
    """取れなかったチャンクの鍵はキャッシュに無いだけ。剪定は異常にせず、生きていない鍵だけ消す。"""
    world = "prune-missing-keys"
    _seed_cache(monkeypatch, tmp_path, world, 5)
    embed_cache._prune_embed_cache(world, {"k00000", "k00001", "not-in-db"})
    assert set(embed_cache._embed_cache_lookup_batch(world, [f"k{i:05d}" for i in range(5)], 1536)) == {"k00000", "k00001"}


def test_prune_embed_cache_uses_a_table_not_a_python_set(monkeypatch, tmp_path):
    """生きている鍵は `live` 表へ溜めて SQL の差で剪定する（鍵を全部は持たない）。剪定後に `live` 表は残らない。"""
    import sqlite3
    world = "prune-live-table"
    p = _seed_cache(monkeypatch, tmp_path, world, 6)
    embed_cache._live_keys_reset(world)
    embed_cache._live_keys_add(world, ["k00001", "k00003"])
    embed_cache._live_keys_add(world, ["k00003", "k00004"])           # 重複は無視される
    embed_cache._prune_embed_cache(world)
    assert set(embed_cache._embed_cache_lookup_batch(world, [f"k{i:05d}" for i in range(6)], 1536)) == {"k00001", "k00003", "k00004"}
    conn = sqlite3.connect(str(p))
    try:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='live'").fetchone() is None
    finally:
        conn.close()
    embed_cache._live_keys_reset(world)                              # 生きている鍵が 1 件も無い＝キャッシュごと消す
    embed_cache._prune_embed_cache(world)
    assert not p.exists()
