"""1 ファイルの再変換（`derived.publish.derive_one`/`publish_one`・`runs.reconvert_one._reconvert_locked`）の契約テスト。

Evidence の生成だけを失敗させて失敗の知らせへ縮退させた xlsx を、1 ファイルだけ変換し直す。
"""
from __future__ import annotations

import pathlib
import uuid

import openpyxl
import pytest

from sherpa import json_io, store, worlds
from sherpa.ingest import source_scan; from sherpa.ingest.runs import graph_reflect, reconvert_one; from sherpa.ingest.derived import evidence_build, publish, conv_cache
from sherpa.store import db, replace_rows
from tests._replace_row import offline_row


def _xlsx(path: pathlib.Path, value: str) -> None:
    wb = openpyxl.Workbook()
    wb.active["A1"] = "項目"
    wb.active["B1"] = value
    wb.save(path)


def _boom(*a, **kw):
    raise RuntimeError("injected")


@pytest.fixture
def world(tmp_path, monkeypatch):
    """a.xlsx が失敗の知らせ・b.xlsx が成功の派生を公開した資料フォルダ（署名 sig1）。"""
    src = tmp_path / "src"
    src.mkdir()
    _xlsx(src / "a.xlsx", "甲の値")
    _xlsx(src / "b.xlsx", "乙の値")
    der = tmp_path / "derived" / "md"
    real = evidence_build._extract_canonical_evidence

    def fail_a(source_path, **kw):
        if pathlib.Path(source_path).name == "a.xlsx":
            raise RuntimeError("injected")
        return real(source_path, **kw)
    with monkeypatch.context() as m:
        m.setattr(evidence_build, "_extract_canonical_evidence", fail_a)
        rep = publish.build_derived(src, der, world_sig="sig1", row=offline_row("w"))
    assert {"doc": "a.xlsx", "reason": "source_parse_failed"} in rep["conversion_failures"]
    w = f"rc-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(worlds, "world_dir", lambda world_id: src)
    monkeypatch.setattr(worlds, "derived_dir", lambda world_id: der.parent)
    monkeypatch.setattr(worlds, "derived_md_dir", lambda world_id: der)
    monkeypatch.setattr(worlds, "derived_rag_dir", lambda world_id: der.parent / "rag")
    manifest = {rel: [m, c, z] for rel, m, c, z in source_scan._scan_dir(src)}
    monkeypatch.setattr(store, "get_world", lambda world_id: {"world_id": world_id, "last_sig": "sig1",
                                                             "last_manifest": manifest})
    store.upsert_world(w, str(src), label=w)
    store.set_world_sig(w, "sig1", manifest)   # 1 文書の行が確定する前回取り込みの明細
    yield w, src, der
    store.clear_failed_docs(w)
    with db._connect() as c:
        replace_rows.drop_world_rows(c, w)
        c.execute("DELETE FROM worlds WHERE world_id=%s", (w,))


def _tree(root: pathlib.Path, rel: str) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and p.relative_to(root).as_posix().startswith(rel)}


def test_derive_one_publishes_same_output_as_full_build_and_leaves_other_docs(world, tmp_path):
    """1 ファイルの再変換は全体の作り直しと同じ出力をそのファイルの分だけ公開し、ほかの文書の派生には触れない。"""
    _w, src, der = world
    layers = [der, der.parent / "rag", der.parent / "ir"]
    other_before = [_tree(d, "b.xlsx") for d in layers]
    other_cache = (conv_cache._conv_cache_root_for(der) / "b.xlsx.key.json").read_bytes()
    assert publish.drop_conversion_cache(der, "a.xlsx", row=offline_row("w"))
    rep = publish.derive_one(src, der, (src / "a.xlsx").resolve(), "a.xlsx", row=offline_row("w"))
    assert not rep.get("error") and not rep["conversion_failures"] and rep["converted"] == 1
    publish.publish_one(der, "a.xlsx", row=offline_row("w"))
    assert evidence_build.failure_notice_reason(json_io.read_json(der / "a.xlsx.md.meta.json")) is None
    assert "甲の値" in (der.parent / "rag" / "a.xlsx.rag.md").read_text(encoding="utf-8")
    assert [_tree(d, "b.xlsx") for d in layers] == other_before
    assert (conv_cache._conv_cache_root_for(der) / "b.xlsx.key.json").read_bytes() == other_cache
    assert (conv_cache._conv_cache_root_for(der) / "a.xlsx.key.json").exists()
    assert not any(d.with_name(d.name + ".staging").exists() for d in layers)
    # 全体の作り直し（キャッシュを使わない）と同じ中身
    full = tmp_path / "full" / "md"
    publish.build_derived(src, full, world_sig="sig1", row=offline_row("w"))
    for layer, name in (("md", "a.xlsx.md"), ("rag", "a.xlsx.rag.md"), ("rag", "a.xlsx.rag_chunks.jsonl"),
                        ("ir", "a.xlsx.evidence.json"), ("ir", "a.xlsx.derived.json")):
        assert (der.parent / layer / name).read_bytes() == (full.parent / layer / name).read_bytes(), name


def test_reconvert_conversion_failure_keeps_published_and_updates_row(world, monkeypatch):
    """変換がまた失敗したら公開中の派生はそのままで、失敗の一覧の行（理由・tries）だけを更新する。"""
    w, _src, der = world
    store.replace_failed_docs(w, {"a.xlsx": "source_parse_failed"})
    before = [_tree(d, "a.xlsx") for d in (der, der.parent / "rag", der.parent / "ir")]
    monkeypatch.setattr(evidence_build, "_extract_canonical_evidence", _boom)
    monkeypatch.setattr(graph_reflect, "_reflect_graph_after_rag_rewrite", lambda world, **_kw: pytest.fail("グラフに触れない"))
    res = reconvert_one.reconvert(w, "a.xlsx", run_id=store.start_ingest_run(w)["id"])
    assert res["status"] == "failed"
    assert [_tree(d, "a.xlsx") for d in (der, der.parent / "rag", der.parent / "ir")] == before
    rows = {r["rel"]: r for r in store.list_failed_docs(w)}
    assert rows["a.xlsx"]["reason"] == "source_parse_failed" and rows["a.xlsx"]["tries"] == 2


def test_reconvert_graph_failure_keeps_row_for_retry(world, monkeypatch):
    """変換は成功してグラフの反映で失敗したら、失敗の一覧は元の理由のまま、その文書の行が残り、もう一度の再変換でやり直せる。"""
    w, _src, der = world
    store.replace_failed_docs(w, {"a.xlsx": "source_parse_failed"})
    monkeypatch.setattr(graph_reflect, "_reflect_graph_after_rag_rewrite", _boom)
    res = reconvert_one.reconvert(w, "a.xlsx", run_id=store.start_ingest_run(w)["id"])
    assert res["status"] == "failed"
    assert res["flags"][-1]["reason"] == "reconvert_graph_failed:RuntimeError"
    assert {r["rel"]: r["reason"] for r in store.list_failed_docs(w)} == {"a.xlsx": "source_parse_failed"}
    assert store.unfinished_docs(w) == ["a.xlsx"]
    assert evidence_build.failure_notice_reason(json_io.read_json(der / "a.xlsx.md.meta.json")) is None



def test_reconvert_stopped_by_low_space_keeps_the_live_index_and_finishes_after_space_returns(world, monkeypatch, tmp_path):
    """全文索引の入れ替えの前に空きが足りないと、公開中の索引はそのままで回は空きの不足で止まり、その文書の行が残る。
    空きを戻してもう一度再変換すると入れ替えきる。外部境界は ES（偽の ES）と空きの照会だけ。"""
    import shutil
    from sherpa import embeddings
    from sherpa.es import base as es_base
    from sherpa.ingest import background
    from _es_doc_fake import DocEs
    w, _src, _der = world
    store.replace_failed_docs(w, {"a.xlsx": "source_parse_failed"})
    es = DocEs(world=w, docs={"b.xlsx#1": {"doc_id": "b.xlsx", "text": "乙の値"}})
    es.indices[es.first]["meta"]["content_sig"] = "sig1"
    es.size, es.free = 2 * 1024 ** 3, 8 * 1024 ** 3
    monkeypatch.setattr(es_base, "_req", es.req)
    monkeypatch.setattr(es_base, "_embed_system_settings_snapshot", lambda: {})
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: None)
    monkeypatch.setattr(worlds, "semantic_dir", lambda world_id: tmp_path / "semantic")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: type("U", (), {"free": 100 * 1024 ** 2})())
    def no_graph(world, *, graph_out=None, **_kw):
        if graph_out is not None:
            graph_out.extend([[], []])
        return 0, 0
    monkeypatch.setattr(graph_reflect, "_reflect_graph_after_rag_rewrite", no_graph)

    def reconvert_in_run():
        run_id = store.start_ingest_run(w)["id"]
        background.bind_run(run_id)
        try:
            return reconvert_one.reconvert(w, "a.xlsx", run_id=run_id)
        finally:
            background.unbind_run()

    res = reconvert_in_run()
    assert res["status"] == "failed" and res["run"]["extraction_snapshot"]["stop_reason"] == background.LOW_DISK_STOP_REASON
    assert any(f["reason"].startswith("low_disk_stop:") for f in res["flags"])
    assert es.aliases[es.alias] == es.first and list(es.indices) == [es.first] and es.visible("a.xlsx") == set()
    assert store.unfinished_docs(w) == ["a.xlsx"]
    es.free = 50 * 1024 ** 3
    monkeypatch.setattr(shutil, "disk_usage", lambda p: type("U", (), {"free": 50 * 1024 ** 3})())
    assert reconvert_in_run()["status"] == "auto_published"
    assert es.visible("a.xlsx") and store.list_failed_docs(w) == []
