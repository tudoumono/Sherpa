"""文字の層が無いスキャン PDF（method=`pdf_scan_ocr`）の OCR の状態を、失敗の一覧へ反映する評価（`scan_pdf_ocr_status.settle`）の単体テスト。

来歴ファイルと grep 用の OCR の平文は実ファイル、失敗の一覧は実 DB。外部境界の OCR job／worker の状態（`store.ocr_jobs` の読み取り）だけ差し替える。
最後に worker の配線（全件 run の後・unchanged の分岐の後で呼ばれること）を固定する。
"""
from __future__ import annotations

import contextlib
import json
import uuid

import pytest

from sherpa import corpus_docs, store, text_encoding, worlds; from sherpa.es import freshness
from sherpa.ingest import evidence_ir, ocr_engine, ocr_text, scan_pdf_ocr_status, world_neo4j; from sherpa.ingest.runs import full_run, change_sync, failed_list
from sherpa.store import ocr_documents, ocr_jobs
from tests._ingest_stubs import sync_offline as _sync
from tests._replace_row import use_offline_rows


@pytest.fixture(autouse=True)
def _offline_rows(monkeypatch):
    use_offline_rows(monkeypatch)

SCAN = "scan/a.pdf"
_HEX = "a" * 64


def _write_meta(dmd, rel, method):
    path = dmd / (rel + ".md.meta.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"arm": "pdf_text", "method": method, "confidence": 1.0, "notes": []}), encoding="utf-8")


def _write_observation(obs_dir, rel, *, texts, content_hash="sha256:" + _HEX):
    """grep 用の平文の木へ、`texts` を本文とする平文を書く（空リストは検索できる文字が無い＝平文を置かない）。"""
    route = {"route_input_id": "in1", "input_kind": "asset", "asset_sha256": "sha256:" + _HEX, "asset_rel_path": "a.png",
             "location": {"page": 1, "scanned": True}, "document_kind": "scan_pdf"}
    rows = [{"route_input": route, "result_observation_set_hash": "sha256:" + _HEX,
             "result_payload": {"inputs": [{"asset_sha256": "sha256:" + _HEX}],
                                "observations": [{"text": t, "searchable": True} for t in texts]}}]
    ocr_text.write(obs_dir, rel, ocr_text.render(rel, source_content_hash=content_hash, published_hash=ocr_text.publication_hash(rows),
                                                  engine_profile_hash="sha256:" + _HEX, rows=rows))


def _write_ir(ir_dir, rel, *, content_hash="sha256:" + _HEX):
    """公開中の Evidence（`{rel}.evidence.json`）を書く。観測の入力が指す要素 e1 とその素材の hash を持つ。"""
    locator = evidence_ir.Locator(part="p")
    cid = evidence_ir.make_coverage_id("object", "image", locator)
    element = evidence_ir.EvidenceElement(
        element_id="e1", type="image", parent_id=None, order=0, value=None,
        locator=locator, coverage_id=cid, extension={"asset_sha256": _HEX})
    ir = evidence_ir.EvidenceIR(
        schema_version=evidence_ir.EVIDENCE_IR_SCHEMA_VERSION, parser_profile="t",
        source=evidence_ir.EvidenceSource(file_type="pdf", content_hash=content_hash), elements=[element],
        coverage=[evidence_ir.CoverageItem(
            coverage_id=cid, scope="object", detected_kind="image", locator=locator,
            status="extracted", content_basis="pixel_only", reason_code="ok", parser_id="t", detail={})])
    evidence_ir.write_json_atomic(ir_dir / (rel + ".evidence.json"), ir)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """スキャン PDF 1件（SCAN）と通常の PDF 1件を持つ人向け MD の木・観測ツリー・OCR の外部状態（worker／job）を用意する。"""
    w = f"ocr-{uuid.uuid4().hex[:8]}"
    dmd, obs = tmp_path / "md", tmp_path / "obs"
    obs.mkdir()
    _write_meta(dmd, SCAN, "pdf_scan_ocr")
    _write_meta(dmd, "plain.pdf", "pdfplumber")
    monkeypatch.setattr(worlds, "derived_md_dir", lambda _w: dmd)
    monkeypatch.setattr(worlds, "observation_tree_dir", lambda _w: obs)
    monkeypatch.setattr(worlds, "derived_ir_dir", lambda _w: tmp_path / "ir")
    _write_ir(tmp_path / "ir", SCAN)
    state = {"available": True, "terminal": False, "unpublished_jobs": 0}
    monkeypatch.setattr(ocr_jobs, "worker_availability_summary", lambda _h: {"available": state["available"]})
    def settled_documents(_w, rels, *, engine_profile_hash):
        state["profile"] = engine_profile_hash
        return set(rels) if state["terminal"] and not state["unpublished_jobs"] else set()

    monkeypatch.setattr(ocr_documents, "settled_documents", settled_documents)
    monkeypatch.setattr("sherpa.store.get_system_settings", lambda **kw: {"ocr_enabled": True})
    try:
        yield w, dmd, obs, state
    finally:
        store.clear_failed_docs(w)


def _reasons(w):
    return {r["rel"]: r["reason"] for r in store.list_failed_docs(w)}


def test_worker_unavailable_is_listed_as_ocr_unavailable(env):
    w, _dmd, _obs, state = env
    state["available"] = False
    scan_pdf_ocr_status.settle(w)
    assert _reasons(w) == {SCAN: "ocr_unavailable"}                    # 通常の PDF は載らない


def test_settled_document_without_observation_is_listed_as_ocr_failed(env):
    w, _dmd, obs, state = env
    state["terminal"] = True
    _write_observation(obs, "other.pdf", texts=["別の資料の文字"])        # 別の rel の観測では足りない
    scan_pdf_ocr_status.settle(w)
    assert _reasons(w) == {SCAN: "ocr_failed"}


def test_publication_state_is_read_for_the_current_engine_profile_only(env):
    w, _dmd, _obs, state = env
    state["terminal"] = True
    scan_pdf_ocr_status.settle(w)
    assert state["profile"] == ocr_engine.profile_hash()


def test_terminal_with_empty_observation_is_ocr_failed(env):
    w, _dmd, obs, state = env
    state["terminal"] = True
    _write_observation(obs, SCAN, texts=[])
    scan_pdf_ocr_status.settle(w)
    assert _reasons(w) == {SCAN: "ocr_failed"}


def test_low_confidence_text_still_counts_because_grep_finds_it(env):
    w, _dmd, obs, state = env
    state["terminal"] = True
    _write_observation(obs, SCAN, texts=["かすれた文字"])                 # 信頼度に依らず検索できる行は平文に入る
    scan_pdf_ocr_status.settle(w)
    assert _reasons(w) == {}


def test_published_observation_is_not_listed_and_clears_ocr_reasons(env):
    w, _dmd, obs, state = env
    store.record_failed_doc(w, SCAN, "ocr_unavailable")
    state["available"] = False                                          # 観測が公開済みなら worker の状態は見ない
    _write_observation(obs, SCAN, texts=["請求書 合計 1,000円"])
    scan_pdf_ocr_status.settle(w)
    assert _reasons(w) == {}


def test_observation_of_a_changed_source_is_not_counted_as_published(env, tmp_path):
    """原本が変わった（公開中の Evidence のハッシュと観測のハッシュが違う）文書は、観測が残っていても公開済みと数えず、失敗の記録を外さない。"""
    w, _dmd, obs, state = env
    state["available"] = False
    store.record_failed_doc(w, SCAN, "ocr_unavailable")
    _write_ir(tmp_path / "ir", SCAN, content_hash="sha256:" + "b" * 64)
    _write_observation(obs, SCAN, texts=["古い原本の文字"])                # 見出しの内容のハッシュは古い原本のもの
    scan_pdf_ocr_status.settle(w)
    assert _reasons(w) == {SCAN: "ocr_unavailable"}


def test_published_observation_keeps_other_failure_reason(env):
    w, _dmd, obs, _state = env
    store.record_failed_doc(w, SCAN, "source_parse_failed")
    _write_observation(obs, SCAN, texts=["本文"])
    scan_pdf_ocr_status.settle(w)
    assert _reasons(w) == {SCAN: "source_parse_failed"}


@pytest.mark.parametrize("terminal, unpublished_jobs", [(False, 0), (True, 1)], ids=["processing", "publishing"])
def test_pending_does_nothing_and_keeps_existing_record(env, terminal, unpublished_jobs):
    w, _dmd, _obs, state = env
    state.update(terminal=terminal, unpublished_jobs=unpublished_jobs)
    scan_pdf_ocr_status.settle(w)
    assert _reasons(w) == {}
    store.record_failed_doc(w, SCAN, "ocr_unavailable")                 # 前回の記録は処理中のあいだ残る
    scan_pdf_ocr_status.settle(w)
    assert _reasons(w) == {SCAN: "ocr_unavailable"}


def test_same_reason_is_not_retried_every_sync(env):
    w, _dmd, _obs, state = env
    state["available"] = False
    scan_pdf_ocr_status.settle(w)
    scan_pdf_ocr_status.settle(w)
    assert [r["tries"] for r in store.list_failed_docs(w)] == [1]


def test_non_scan_method_does_nothing(env):
    w, dmd, _obs, state = env
    _write_meta(dmd, SCAN, "pdfplumber")                                # 通常に変換できた PDF
    state["available"] = False
    scan_pdf_ocr_status.settle(w)
    assert _reasons(w) == {}


def test_ocr_disabled_records_unavailable_even_when_worker_is_up(env, monkeypatch):
    w, dmd, _obs, state = env
    _write_meta(dmd, SCAN, scan_pdf_ocr_status.SCAN_OCR_METHOD)
    monkeypatch.setenv("SHERPA_OCR_ENABLED", "0")
    state["available"] = True
    scan_pdf_ocr_status.settle(w)
    assert _reasons(w) == {SCAN: "ocr_unavailable"}


def test_unexpected_error_is_swallowed(env, monkeypatch):
    w, _dmd, _obs, _state = env

    def boom(_h):
        raise RuntimeError("db down")
    monkeypatch.setattr(ocr_jobs, "worker_availability_summary", boom)
    scan_pdf_ocr_status.settle(w)                                # 取り込みの失敗にしない
    assert _reasons(w) == {}


def test_catalog_describes_ocr_reasons_without_falling_to_other():
    from sherpa.ingest import failure_reasons
    for code in ("ocr_unavailable", "ocr_failed"):
        assert failure_reasons.describe(code)["code"] == code


# ---- worker の配線 ----

@pytest.mark.parametrize("res, called", [
    ({"status": "auto_published"}, True),
    ({"status": "auto_published_with_flags"}, True),
    ({"status": "failed"}, False),
    ({"status": "auto_published", "_pending_finalize": {}}, False),
], ids=["published", "published-flags", "failed", "pending-finalize"])
def test_full_run_settles_after_run_record(monkeypatch, res, called):
    order = []
    monkeypatch.setattr(full_run, "_run_locked_body", lambda world, **kw: order.append("record") or res)
    monkeypatch.setattr(scan_pdf_ocr_status, "settle", lambda world, sig=None: order.append("settle"))
    assert full_run._run_locked("w") is res
    assert order == (["record", "settle"] if called else ["record"])


def test_unchanged_sync_settles_the_world(monkeypatch, tmp_path):
    calls = []

    @contextlib.contextmanager
    def _noop_lock(world_id):
        yield
    monkeypatch.setattr(store, "world_lock", _noop_lock)
    monkeypatch.setattr(store, "get_world",
                        lambda world: {"last_sig": "sig", "last_manifest": {}, "last_doc_count": 0,
                                       "last_scan_report": text_encoding.stamp_detect_version(corpus_docs.empty_scan_report())})
    monkeypatch.setattr(corpus_docs, "scan_report_missing_fields", lambda report: [])
    monkeypatch.setattr(full_run, "world_state", lambda world, **kw: ("sig", {}))
    monkeypatch.setattr(change_sync, "_derived_stale", lambda world: False)
    monkeypatch.setattr(failed_list, "_seed_failed_docs_locked", lambda world: False)
    monkeypatch.setattr(failed_list, "_settle_notice_markers", lambda world, sig: None)
    monkeypatch.setattr(change_sync, "_refresh_derived_representations", lambda world, sig, **kw: (None, None, None))
    monkeypatch.setattr(world_neo4j, "check_graph_counts", lambda *a, **kw: None)
    monkeypatch.setattr(freshness, "needs_reindex", lambda world, sig, **kw: False)
    monkeypatch.setattr(freshness.base, "available", lambda: False)
    monkeypatch.setattr(full_run, "run", lambda *a, **kw: pytest.fail("全件 run は走らない"))
    monkeypatch.setattr(scan_pdf_ocr_status, "settle", lambda world: calls.append(world))
    res = _sync("w", reflect=False)
    assert res["status"] == "unchanged" and calls == ["w"]

