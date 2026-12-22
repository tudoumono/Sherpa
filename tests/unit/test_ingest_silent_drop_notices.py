"""取り込みで黙って落とした・粗くしたものを、件数つきで状態（`/worlds/{id}/status`）と来歴に出す。

上限・退避の値は変えず、落とした事実を数えて残すだけ（外部境界＝ES の `_req`・埋め込み・VLM だけ差し替える）。
"""
from __future__ import annotations

import os
import sys
import types
import io
import urllib.error

import pytest

from _run_status_view import flag_counts, status_view
from sherpa import corpus_docs, doc_text, embeddings, es_publish, graph_coverage, store, worlds; from sherpa.es import base as es_base, embed_keep, indices, build
from sherpa.ingest import text_kind, world_graph; from sherpa.ingest.derived import convert
from sherpa.ingest.arms import ArmResult, vision_arm
from sherpa.routers.world_admin import run_summary
from _es_index_meta import missing_alias
from tests._replace_row import offline_row

pytestmark = pytest.mark.usefixtures("upstream_only_registry")


def _row(rep=None):
    base = corpus_docs.empty_scan_report()
    return {"last_scan_report": {**base, **(rep or {})}, "last_scan_report_at": None}


def _stub_runs(monkeypatch, snapshot=None, es_snapshot=None):
    monkeypatch.setattr(store, "get_recent_es_attempts", lambda wid, limit=200: [es_snapshot] if es_snapshot else [])
    monkeypatch.setattr(store, "get_latest_run_status",
                        lambda wid, limit=200: status_view({"status": "auto_published_with_flags",
                                                 "extraction_snapshot": snapshot or {}}))
    monkeypatch.setattr(store, "get_latest_published_run_summary", lambda wid: None)
    monkeypatch.setattr(store, "get_latest_es_run_summary",
                        lambda wid: {"extraction_snapshot": {"es": es_snapshot}} if es_snapshot else None)


def test_unreadable_folder_and_symlink_are_counted_not_silently_skipped(monkeypatch, tmp_path):
    """権限で開けないフォルダとシンボリックリンクは、`scan_report` の件数と状態の通知に出る（無かったことにしない）。"""
    wd = tmp_path / "world"
    (wd / "open").mkdir(parents=True)
    (wd / "open" / "a.txt").write_text("本文", encoding="utf-8")
    locked = wd / "locked"
    locked.mkdir()
    (locked / "b.txt").write_text("見えない", encoding="utf-8")
    (wd / "link.txt").symlink_to(wd / "open" / "a.txt")
    monkeypatch.setattr(worlds, "world_dir", lambda w: wd)
    monkeypatch.setattr(worlds, "derived_md_dir", lambda w: tmp_path / "derived")
    monkeypatch.setattr(worlds, "derived_rag_dir", lambda w: tmp_path / "derived")
    monkeypatch.setattr(worlds, "observation_tree_dir", lambda w: None)
    os.chmod(locked, 0)
    try:
        rep = corpus_docs.scan_report("w")
    finally:
        os.chmod(locked, 0o755)

    assert rep["scanned"] == 1
    assert rep["walk_skipped"] == {"symlink": 1, "unreadable_dir": 1}
    _stub_runs(monkeypatch)
    summary = run_summary._ingest_summary("w", _row({"walk_skipped": rep["walk_skipped"]}))
    assert {"code": "walk_unreadable_dir", "count": 1} in summary["ingest_notices"]
    assert {"code": "walk_symlink", "count": 1} in summary["ingest_notices"]


def _fake_pdfium(monkeypatch, pages: int):
    class _Page:
        def close(self):
            pass

    class _Doc:
        def __init__(self, path):
            pass

        def __len__(self):
            return pages

        def __getitem__(self, i):
            return _Page()

        def close(self):
            pass

    class _Img:
        def save(self, path, format=None):
            open(path, "wb").write(b"png")

        def close(self):
            pass

    mod = types.ModuleType("pypdfium2")
    mod.PdfDocument = _Doc
    monkeypatch.setitem(sys.modules, "pypdfium2", mod)
    from sherpa.ingest.arms import raster
    monkeypatch.setattr(raster, "_rasterize_page", lambda page: _Img())


def test_scanned_pdf_unread_pages_are_recorded_in_provenance(monkeypatch, tmp_path):
    """21 ページ以上のスキャン PDF: 上限で読まなかったページ・読み取りに失敗したページ・時間予算で打ち切ったページを来歴に残し、本文は変えない。"""
    _fake_pdfium(monkeypatch, pages=25)
    calls = []

    def fake_vlm(image_path, cfg, timeout):
        calls.append(image_path.name)
        return None if image_path.name == "page_3.png" else "本文"

    monkeypatch.setattr(vision_arm, "_vlm_read", fake_vlm)
    arm = vision_arm.VisionArm()
    text, pages_done, notes = arm._read_pdf(tmp_path / "scan.pdf", {"provider": "ollama", "model": "m"})

    assert pages_done == 20 and len(calls) == 20
    assert "## ページ 3" not in text and "## ページ 4" in text   # 本文は読めたページだけ（従来どおり）
    md = tmp_path / "scan.pdf.md"
    convert._write_provenance(md, "vision", ArmResult(md="x", method="vision", confidence=0.4, notes=notes))
    assert corpus_docs.provenance_summary(md)["pdf_pages"] == {"total": 25, "over_limit": 5, "unread": 1}

    monkeypatch.setattr(vision_arm, "_vlm_timeout_sec", lambda: -1.0)   # 予算が最初から尽きている
    _text, done, notes = arm._read_pdf(tmp_path / "scan.pdf", {"provider": "ollama", "model": "m"})
    assert done == 0 and "pdf_pages_budget_cut=20" in notes

    # 全ページが空・失敗でも変換失敗は変えず（md=None）、読めなかったページ数を失敗の記録へ載せる
    monkeypatch.setattr(vision_arm, "_vlm_timeout_sec", lambda: 60.0)
    monkeypatch.setattr(vision_arm, "_vlm_read", lambda *a, **k: None)
    monkeypatch.setattr(vision_arm, "resolve_vlm", lambda: {"provider": "ollama", "model": "m"})
    res = arm.convert(tmp_path / "scan.pdf")
    assert res.md is None
    from sherpa.ingest.runs import failed_list
    entry = {"doc": "scan.pdf", "reason": "conversion_failed", "pdf_pages": corpus_docs._pdf_pages_summary(res.notes)}
    md2 = tmp_path / "fig.docx.md"   # サイドカー作成前に集計した図の切り詰めは、書くときに失われない
    convert._write_provenance(md2, "ooxml", ArmResult(md="x", method="ooxml", confidence=1.0),
                                extra_meta={"metafile_truncated": {"lines_dropped": 3}})
    assert corpus_docs.provenance_summary(md2)["metafile_truncated"] == {"lines_dropped": 3}
    md3 = tmp_path / "other.docx.md"   # 保留はファイルごとの入れ物だけ＝モジュールに残らず、別の書き込みへ漏れない
    convert._write_provenance(md3, "ooxml", ArmResult(md="x", method="ooxml", confidence=1.0))
    assert "metafile_truncated" not in (corpus_docs.provenance_summary(md3) or {})
    assert not hasattr(convert, "_DEFERRED_PROVENANCE")
    item = failed_list._failed_files_summary({"conversion_failures": [entry]})["items"][0]
    assert item["pdf_pages"] == {"total": 25, "over_limit": 5, "unread": 20}


def test_source_not_in_graph_is_reported_in_coverage_and_status(monkeypatch, tmp_path):
    """大きすぎてグラフに入れなかったソースは、グラフの coverage（`source_unparsed`）と状態の通知に出る（「関係が無い」と区別する）。"""
    wd = tmp_path / "world"
    wd.mkdir()
    (wd / "big.cbl").write_text("       IDENTIFICATION DIVISION.\n" * 20, encoding="utf-8")
    monkeypatch.setattr(worlds, "world_dir", lambda w: wd)
    monkeypatch.setattr(text_kind, "MAX_BYTES", 64)
    _nodes, _edges, flags = world_graph.build_world(wd, "w")
    flags = flags + [{"reason": "dropped_syntax", "from": "part.js", "why": "js_dynamic_url"},   # 一部の省略は数えない
                     {"reason": "dropped_syntax", "from": "part.java", "why": "syntax_error"}]     # 主体を作った上での構文エラーも数えない

    info = world_graph.unparsed_sources_from_flags(flags)
    assert info == {"syntax": 0, "size_exceeded": 1}
    assert world_graph.unparsed_sources_from_flags(
        [{"reason": "source_not_registered", "from": "x.xml"}]) == {"syntax": 1, "size_exceeded": 0}
    cov = graph_coverage.Coverage()
    graph_coverage.attach_plugin_failures(cov, lambda: [], graph_coverage.STAGE_IMPACT,
                                          read_unparsed=lambda: info)
    assert cov.as_dict()["limits"] == [{"kind": "source_unparsed", "stage": "impact", "count": 1}]
    from sherpa.ext import search
    assert search.ExtLimit(**{"kind": "source_unparsed", "count": 1}).count == 1
    assert not cov.as_dict()["complete"]
    legacy = graph_coverage.Coverage()   # 保存の無い旧グラフ（None）は申告しない
    graph_coverage.attach_plugin_failures(legacy, lambda: [], None, read_unparsed=lambda: None)
    assert legacy.as_dict()["complete"]

    _stub_runs(monkeypatch, snapshot={"flags": flags})   # action の無い flag も状態から落ちない
    summary = run_summary._ingest_summary("w", _row())
    assert {"code": "graph_source_oversize", "count": 1} in summary["ingest_notices"]


def _es_env(monkeypatch, tmp_path, docs, read):
    monkeypatch.setattr(corpus_docs, "world_documents", lambda w, **kw: docs)
    monkeypatch.setattr(doc_text, "read_world_doc_text", read)
    monkeypatch.setattr(es_base, "available", lambda: True)
    monkeypatch.setattr(es_publish, "delete_world", lambda w: True)
    monkeypatch.setattr(worlds, "derived_dir", lambda w: tmp_path / w)
    puts = []

    def req(method, path, body=None, **kw):
        if method == "GET" and path.endswith("/_mapping"):
            raise urllib.error.HTTPError(path, 404, "missing", {}, io.BytesIO(b'{"error":{"type":"index_not_found_exception"}}'))
        if path.startswith("/_alias/"):
            raise missing_alias(path)
        if path.startswith("/_cat/indices/"):
            return []
        if method == "PUT":
            puts.append(body["mappings"]["properties"]["text"]["analyzer"])
            if puts[-1] == "kuromoji":
                raise urllib.error.HTTPError(path, 400, "bad", {}, io.BytesIO(b'{"error":"Unknown tokenizer type [kuromoji_tokenizer]"}'))
        return {}

    monkeypatch.setattr(es_base, "_req", req)
    return puts


def test_es_japanese_analyzer_missing_stops_instead_of_switching_to_standard(monkeypatch, tmp_path):
    """日本語アナライザを作れないとき、標準アナライザで作り直さず、止めて理由を返す（解析の方式を黙って変えない）。"""
    docs = [{"name": "a.md", "md_path": None, "top_scope": "t"}]
    puts = _es_env(monkeypatch, tmp_path, docs, lambda w, d: "本文")
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: None)
    res = build.index_world("w", row=offline_row("w"))

    assert puts == ["kuromoji"]
    assert res["error"] == "analyzer_unavailable" and res["indexed"] == 0 and "analyzer_fallback" not in res


def test_es_degraded_docs_and_bm25_only_are_recorded_without_extra_embedding_calls(monkeypatch, tmp_path):
    """本文を読めず外した文書・埋め込み失敗の BM25 のみ降格は結果に残る。通知のために埋め込みを呼び直さない。"""
    from sherpa.ingest.runs import es_step
    docs = [{"name": "ok.md", "md_path": None, "top_scope": "t", "branch": "office"},
            {"name": "gone.md", "md_path": None, "top_scope": "t", "branch": "office"}]
    _es_env(monkeypatch, tmp_path, docs, lambda w, d: None if d["name"] == "gone.md" else "本文")
    monkeypatch.setattr(indices, "ensure_index", lambda w, dim=None, emeta=None: True)
    monkeypatch.setattr(embeddings, "cfg",
                        lambda settings=None, **kw: {"provider": "p", "model": "m", "dim": 3})
    monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)
    embed_calls = []

    def failing_embed(texts, ec, **kw):
        embed_calls.append(len(texts))
        return None

    monkeypatch.setattr(embeddings, "embed", failing_embed)
    res = build.index_world("w", row=offline_row("w"))

    assert res["rag_degraded_by_reason"] == {"text_read_failed": 1}
    assert res["embed_degraded"] is True and res["vectors"] is False
    assert embed_calls == [1 + len(embed_keep.REF_TEXTS)]   # 索引に入る 1 チャンク（と宛先の確かめの文）の 1 回だけ（通知で増えない）
    summary = es_step._es_summary(res)
    assert summary["rag_degraded_by_reason"] == {"text_read_failed": 1} and summary["embed_degraded"] is True
    _stub_runs(monkeypatch, es_snapshot=summary)
    codes = {n["code"]: n["count"] for n in run_summary._ingest_summary("w", _row())["ingest_notices"]}
    assert codes == {"es_text_read_failed": 1, "es_embed_failed_bm25_only": 1}
    _stub_runs(monkeypatch, es_snapshot={"available": True, "error": None, "rag_degraded_by_reason": {"empty_text": 2}})
    assert {"code": "es_empty_text", "count": 2} in run_summary._ingest_summary("w", _row())["ingest_notices"]


def test_es_vectors_missing_is_shown_as_a_notice_but_not_alongside_the_all_missing_notice(monkeypatch):
    """ベクトルの無いチャンクの件数が取り込みの結果に出る。全部が未変換のときは既存の通知だけにする。"""
    from sherpa.ingest.runs import es_step
    summary = es_step._es_summary({"available": True, "chunks": 10, "vectors_missing": 3, "vectors_filled": 2})
    assert summary["vectors_missing"] == 3 and summary["vectors_filled"] == 2
    _stub_runs(monkeypatch, es_snapshot=summary)
    assert {"code": "es_vectors_missing", "count": 3} in run_summary._ingest_summary("w", _row())["ingest_notices"]
    _stub_runs(monkeypatch, es_snapshot={**summary, "embed_degraded": True})
    codes = {n["code"] for n in run_summary._ingest_summary("w", _row())["ingest_notices"]}
    assert "es_vectors_missing" not in codes and "es_embed_failed_bm25_only" in codes
    assert "vectors_missing" not in es_step._es_summary({"available": True, "vectors_missing": 0})   # 0 件は載せない


def test_vectors_missing_notice_clears_after_a_fill_only_run(monkeypatch):
    """取れなかったベクトルを後の更新（足し直しだけ・反映済みの印が付かない run）で足し終えたら、通知は消える。"""
    from sherpa.ingest.runs import es_step
    first = es_step._es_summary({"available": True, "chunks": 10, "vectors_missing": 3,
                                "rag_degraded_by_reason": {"empty_text": 2}})
    runs = [first]                                   # 新しい順の ES 記録
    monkeypatch.setattr(store, "get_recent_es_attempts", lambda wid, limit=200: list(runs))
    monkeypatch.setattr(store, "get_latest_es_success", lambda wid: next(
        (r for r in runs if r.get("available") is True and not r.get("error")), None))
    monkeypatch.setattr(store, "get_latest_run_status",
                        lambda wid, limit=200: status_view({"status": "auto_published", "extraction_snapshot": {}}))
    monkeypatch.setattr(store, "get_latest_published_run_summary", lambda wid: None)
    monkeypatch.setattr(store, "get_latest_es_run_summary", lambda wid: {"extraction_snapshot": {"es": first}})
    codes = lambda: {n["code"] for n in run_summary._ingest_summary("w", _row())["ingest_notices"]}   # noqa: E731
    assert "es_vectors_missing" in codes()

    for reason in ("count_failed", "unavailable", "fill_failed"):
        runs.insert(0, es_step._with_fill(None, {"filled": 0, "missing": None, "error": reason}, "w"))
        assert codes() == {"es_empty_text"}

    runs.insert(0, es_step._with_fill(None, {"filled": 3, "missing": 0}, "w"))     # 足し直しだけの更新（ES の要約なし）
    assert codes() == {"es_empty_text"}              # 残りの印は消え、索引を作ったときの注意は引き継がれる


def test_many_md_failures_are_shown_as_a_notice_and_a_few_are_not(monkeypatch):
    """MD 化で作れなかった文書が候補の割合を超えた run だけ、件数のお知らせを出す（少ないときは失敗の一覧だけ）。"""
    many = [{"doc": None, "action": "warn", "reason": "office_md:derived_partial:rag_failed=12", "count": 12, "many": True}]
    few = [{"doc": None, "action": "warn", "reason": "office_md:derived_partial:rag_failed=2", "count": 2, "many": False}]
    assert {"code": "md_docs_failed_many", "count": 12} in run_summary._ingest_notices({}, flag_counts(many), None)
    assert all(n["code"] != "md_docs_failed_many" for n in run_summary._ingest_notices({}, flag_counts(few), None))
