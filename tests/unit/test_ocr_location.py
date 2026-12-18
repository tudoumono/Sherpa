"""読む画像の一覧に入る画像の場所と文書の種別（OCR の平文の見出し・grep の当たりの場所の元）。"""
from __future__ import annotations

import hashlib
import uuid
from dataclasses import replace

import pytest

from sherpa import store
from sherpa.ingest import evidence_ir, ocr_location, ocr_router
from sherpa.store import ocr_jobs
from tests._replace_row import offline_row


SOURCE_HASH = "sha256:" + "a" * 64
ASSET_HASH = "sha256:" + hashlib.sha256(b"image-bytes").hexdigest()


def _element(element_id, element_type, *, order=1, value=None, extension=None, **locator):
    part = locator.pop("part", "part-1")
    return evidence_ir.EvidenceElement(
        element_id=element_id, type=element_type, parent_id=None, order=order, value=value,
        locator=evidence_ir.Locator(part=part, **locator), coverage_id="coverage-1", extension=extension or {},
    )


def _ir(file_type, *elements):
    locator = evidence_ir.Locator(part="part-1")
    coverage_id = evidence_ir.make_coverage_id("part", "part", locator)
    return evidence_ir.EvidenceIR(
        schema_version=evidence_ir.EVIDENCE_IR_SCHEMA_VERSION,
        parser_profile=evidence_ir.EVIDENCE_PARSER_PROFILE,
        source=evidence_ir.EvidenceSource(file_type=file_type, content_hash=SOURCE_HASH),
        elements=[replace(item, coverage_id=coverage_id) for item in elements],
        coverage=[evidence_ir.CoverageItem(
            coverage_id=coverage_id, scope="part", detected_kind="part", locator=locator, status="extracted",
            content_basis="structured", reason_code="extracted", parser_id="test", detail={},
        )],
    )


def _asset():
    return ocr_router.AssetBinding(
        asset_sha256=ASSET_HASH, relative_path=ASSET_HASH[7:] + ".png", media_type="image/png", pixel_size=[64, 48],
    )


def _picture(element_id="picture-1", **locator):
    return _element(element_id, "picture", extension={"asset_sha256": ASSET_HASH, "pixel_size": [64, 48]}, **locator)


def _selected(manifest):
    return [item for item in manifest.decisions if item.status == "selected"]


def test_excel_picture_records_sheet_and_anchor_cell_range():
    ir = _ir("xlsx", _picture(sheet="手順", cell_range="C12:E20"))
    (decision,) = _selected(ocr_router.build_manifest(ir, source_rel_path="手順書/操作.xlsx", assets=[_asset()]))
    assert decision.location == {"sheet": "手順", "cell_range": "C12:E20"}
    assert decision.document_kind is None


def test_pdf_without_any_text_layer_is_a_scan_pdf_and_each_page_is_marked_scanned():
    page = _element("page-1", "page", page=1)
    ir = _ir("pdf", page, _picture(page=1))
    (decision,) = _selected(ocr_router.build_manifest(ir, source_rel_path="scan.pdf", assets=[_asset()]))
    assert decision.document_kind == ocr_location.SCAN_PDF
    assert decision.location == {"page": 1, "scanned": True}


def test_pdf_with_text_on_some_page_is_not_a_scan_pdf():
    pages = [_element("page-1", "page", page=1), _element("page-2", "page", page=2)]
    text = _element("text-1", "text_object", value="本文", page=1)
    ir = _ir("pdf", *pages, text, _picture(page=1))
    decisions = _selected(ocr_router.build_manifest(ir, source_rel_path="mix.pdf", assets=[_asset()]))
    assert {item.document_kind for item in decisions} == {ocr_location.PDF}
    assert {(item.input_kind, (item.location or {}).get("scanned")) for item in decisions} == {
        ("asset", None), ("page_render", True)}


def test_standalone_image_is_an_image_document():
    ir = _ir("png", _picture(part="standalone-image"))
    (decision,) = _selected(ocr_router.build_manifest(ir, source_rel_path="写し.png", assets=[_asset()]))
    assert decision.document_kind == ocr_location.IMAGE


def test_word_picture_gets_the_nearest_previous_paragraph_as_a_hint():
    ir = _ir(
        "docx",
        _element("p-1", "paragraph", order=1, value="はじめに"),
        _element("p-2", "heading", order=3, value="  画面の\n操作手順  "),
        _picture(order=4),
        _element("p-3", "paragraph", order=5, value="あとがき"),
    )
    (decision,) = _selected(ocr_router.build_manifest(ir, source_rel_path="手順.docx", assets=[_asset()]))
    assert decision.location == {"paragraph": "画面の 操作手順"}


def test_reenqueue_with_new_location_rewrites_the_job_and_asks_for_republication():
    """場所の情報が無い古い仕事の行も、振り分けを作り直した展開で場所が入り、公開をやり直す（平文に場所が入る）。"""
    try:
        store.init_schema()
    except Exception as exc:
        pytest.skip(f"infra down: {exc}")
    world = "test-ocr-location-" + uuid.uuid4().hex
    profile = "sha256:" + "e" * 64
    ir = _ir("xlsx", _picture(sheet="手順", cell_range="C12:E20"))
    manifest = ocr_router.build_manifest(ir, source_rel_path="doc/a.xlsx", assets=[_asset()])
    old = replace(manifest, decisions=[replace(item, location=None, document_kind=None) for item in manifest.decisions])
    try:
        ocr_jobs.enqueue_manifest_jobs(world, old, engine_profile_hash=profile)

        def state():
            with ocr_jobs._connect() as connection:
                job = connection.execute("SELECT route_input FROM ocr_jobs WHERE world=%s", (world,)).fetchone()
                doc = connection.execute("SELECT change_seq FROM ocr_documents WHERE world=%s", (world,)).fetchone()
            return job["route_input"].get("location"), int(doc["change_seq"])

        _, seq_before = state()
        ocr_jobs.enqueue_manifest_jobs(world, old, engine_profile_hash=profile)
        assert state() == (None, seq_before)
        ocr_jobs.enqueue_manifest_jobs(world, manifest, engine_profile_hash=profile)
        assert state() == ({"sheet": "手順", "cell_range": "C12:E20"}, seq_before + 1)
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))
