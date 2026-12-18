from __future__ import annotations

import hashlib
from dataclasses import replace

import pytest

from sherpa.ingest import evidence_ir, ocr_router


SOURCE_HASH = "sha256:" + "a" * 64
ASSET_HASH = "sha256:" + hashlib.sha256(b"image-bytes").hexdigest()


def _element(
    element_id: str,
    element_type: str,
    *,
    page: int = 1,
    value=None,
    extension=None,
    visibility: str = "visible",
):
    return evidence_ir.EvidenceElement(
        element_id=element_id,
        type=element_type,
        parent_id="page-1" if element_id != "page-1" else None,
        order=1,
        value=value,
        locator=evidence_ir.Locator(part=f"page:{page}", page=page),
        coverage_id="coverage-1",
        visibility=visibility,
        extension=extension or {},
    )


def _ir(*elements):
    locator = evidence_ir.Locator(part="page:1")
    coverage_id = evidence_ir.make_coverage_id("part", "page", locator)
    normalized_elements = [replace(element, coverage_id=coverage_id) for element in elements]
    return evidence_ir.EvidenceIR(
        schema_version=evidence_ir.EVIDENCE_IR_SCHEMA_VERSION,
        parser_profile=evidence_ir.EVIDENCE_PARSER_PROFILE,
        source=evidence_ir.EvidenceSource(file_type="pdf", content_hash=SOURCE_HASH),
        elements=normalized_elements,
        coverage=[evidence_ir.CoverageItem(
            coverage_id=coverage_id, scope="part", detected_kind="page", locator=locator, status="extracted",
            content_basis="structured", reason_code="extracted", parser_id="test", detail={},
        )],
    )


def _asset():
    return ocr_router.AssetBinding(
        asset_sha256=ASSET_HASH,
        relative_path=hashlib.sha256(b"image-bytes").hexdigest() + ".png",
        media_type="image/png",
        pixel_size=[64, 48],
    )


def test_usable_page_image_is_selected_and_page_render_is_excluded():
    page = _element("page-1", "page")
    picture = _element("picture-1", "image_fill", extension={"asset_sha256": ASSET_HASH, "pixel_size": [64, 48]})
    manifest = ocr_router.build_manifest(
        _ir(page, picture), source_rel_path="sub/document.pdf", assets=[_asset()],
    )

    image = next(item for item in manifest.decisions if item.input_kind == "asset")
    page_render = next(item for item in manifest.decisions if item.input_kind == "page_render")
    assert image.status == "selected"
    assert page_render.status == "excluded"
    assert page_render.reason_code == "usable_page_image_present"
    assert ocr_router.validation_errors(manifest, ir=_ir(page, picture)) == []


def test_small_and_hidden_images_are_excluded_and_unknown_size_is_kept():
    page = _element("page-1", "page")
    text = _element("text-1", "text_object", value="現行テキスト")
    small = _element("small", "picture", extension={"asset_sha256": ASSET_HASH, "pixel_size": [31, 4000]})
    edge = _element("edge", "picture", extension={"asset_sha256": ASSET_HASH, "pixel_size": [32, 4000]})
    hidden = _element(
        "hidden", "picture", extension={"asset_sha256": ASSET_HASH, "pixel_size": [64, 48]}, visibility="hidden",
    )
    unknown = _element("unknown", "picture", extension={"asset_sha256": ASSET_HASH})
    binding = replace(_asset(), pixel_size=None)
    manifest = ocr_router.build_manifest(
        _ir(page, text, small, edge, hidden, unknown), source_rel_path="doc.pdf", assets=[binding],
    )

    by_target = {item.target_evidence_id: item for item in manifest.decisions if item.input_kind == "asset"}
    assert (by_target["small"].status, by_target["small"].reason_code, by_target["small"].priority) == (
        "excluded", "small_image", 0)
    assert (by_target["hidden"].status, by_target["hidden"].reason_code, by_target["hidden"].priority) == (
        "excluded", "hidden_image", 0)
    assert by_target["edge"].status == "selected"
    assert by_target["unknown"].status == "selected"


def test_binding_pixel_size_is_used_when_the_candidate_has_none():
    page = _element("page-1", "page")
    tiny = _element("tiny", "picture", extension={"asset_sha256": ASSET_HASH})
    binding = replace(_asset(), pixel_size=[20, 10])
    manifest = ocr_router.build_manifest(_ir(page, tiny), source_rel_path="doc.pdf", assets=[binding])

    image = next(item for item in manifest.decisions if item.input_kind == "asset")
    assert (image.status, image.reason_code) == ("excluded", "small_image")


def test_image_on_a_page_without_text_layer_is_scan_page_image_with_scan_priority():
    page = _element("page-1", "page")
    picture = _element("picture-1", "image_xobject", extension={"asset_sha256": ASSET_HASH, "pixel_size": [64, 48]})
    manifest = ocr_router.build_manifest(_ir(page, picture), source_rel_path="scan.pdf", assets=[_asset()])

    image = next(item for item in manifest.decisions if item.input_kind == "asset")
    assert (image.status, image.reason_code) == ("selected", "scan_page_image")
    assert image.priority == ocr_router.SCAN_PAGE_PRIORITY == 200


def test_image_on_a_page_with_text_layer_keeps_the_pasted_image_priority():
    page = _element("page-1", "page")
    text = _element("text-1", "text_object", value="現行テキスト")
    picture = _element("picture-1", "image_xobject", extension={"asset_sha256": ASSET_HASH, "pixel_size": [64, 48]})
    manifest = ocr_router.build_manifest(_ir(page, text, picture), source_rel_path="doc.pdf", assets=[_asset()])

    image = next(item for item in manifest.decisions if item.input_kind == "asset")
    assert (image.status, image.reason_code) == ("selected", "evidence_raster_asset")
    assert image.priority == ocr_router.RASTER_PRIORITY_MAX == 100


def test_office_image_without_page_is_a_pasted_image():
    picture = evidence_ir.EvidenceElement(
        element_id="picture-1", type="picture", parent_id=None, order=1, value=None,
        locator=evidence_ir.Locator(part="word/document.xml"), coverage_id="coverage-1",
        extension={"asset_sha256": ASSET_HASH, "pixel_size": [64, 48]},
    )
    manifest = ocr_router.build_manifest(_ir(picture), source_rel_path="doc.docx", assets=[_asset()])

    image = manifest.decisions[0]
    assert (image.status, image.reason_code, image.priority) == ("selected", "evidence_raster_asset", 100)


def test_scan_page_with_only_small_or_hidden_images_is_read_by_page_render():
    page = _element("page-1", "page")
    small = _element("small", "picture", extension={"asset_sha256": ASSET_HASH, "pixel_size": [20, 10]})
    hidden = _element(
        "hidden", "picture", extension={"asset_sha256": ASSET_HASH, "pixel_size": [64, 48]}, visibility="hidden",
    )
    manifest = ocr_router.build_manifest(_ir(page, small, hidden), source_rel_path="scan.pdf", assets=[_asset()])

    assert {item.status for item in manifest.decisions if item.input_kind == "asset"} == {"excluded"}
    page_render = next(item for item in manifest.decisions if item.input_kind == "page_render")
    assert (page_render.status, page_render.reason_code, page_render.priority) == (
        "selected", "scan_page_render_fallback", ocr_router.SCAN_PAGE_PRIORITY)


def test_shape_fill_and_every_nested_raster_asset_are_routed():
    second_bytes = b"second-image"
    second_hash = "sha256:" + hashlib.sha256(second_bytes).hexdigest()
    shape = _element(
        "shape-1",
        "shape",
        extension={
            "asset_role": "shape_fill",
            "assets": [
                {"asset_role": "shape_fill", "asset_sha256": ASSET_HASH, "pixel_size": [64, 48]},
                {"asset_role": "shape_fill", "asset_sha256": second_hash, "pixel_size": [80, 60]},
            ],
        },
    )
    second = ocr_router.AssetBinding(
        asset_sha256=second_hash,
        relative_path=hashlib.sha256(second_bytes).hexdigest() + ".png",
        media_type="image/png",
        pixel_size=[80, 60],
    )

    manifest = ocr_router.build_manifest(
        _ir(shape), source_rel_path="sub/design.pptx", assets=[_asset(), second],
    )

    decisions = [item for item in manifest.decisions if item.input_kind == "asset"]
    assert len(decisions) == 2
    assert {item.status for item in decisions} == {"selected"}
    assert {item.asset_sha256 for item in decisions} == {ASSET_HASH, second_hash}
    assert {item.detail["asset_role"] for item in decisions if item.detail} == {"shape_fill"}


def test_same_bytes_at_two_relationships_keep_two_routes_and_share_only_worker_cache():
    shape = _element(
        "shape-duplicate",
        "shape",
        extension={
            "asset_role": "shape_fill",
            "assets": [
                {"asset_role": "shape_fill", "asset_sha256": ASSET_HASH, "relationship_id": "rId1"},
                {"asset_role": "shape_fill", "asset_sha256": ASSET_HASH, "relationship_id": "rId2"},
            ],
        },
    )

    manifest = ocr_router.build_manifest(
        _ir(shape), source_rel_path="sub/design.xlsx", assets=[_asset()],
    )

    decisions = [item for item in manifest.decisions if item.input_kind == "asset"]
    assert len(decisions) == 2
    assert len({item.route_input_id for item in decisions}) == 2
    assert {item.asset_sha256 for item in decisions} == {ASSET_HASH}


def test_page_render_is_selected_only_without_current_text_or_usable_image():
    page = _element("page-1", "page")
    current = _element("text-1", "text_object", value="現行テキスト")
    with_text = ocr_router.build_manifest(_ir(page, current), source_rel_path="scan.pdf", assets=[])
    assert with_text.decisions[0].status == "excluded"
    assert with_text.decisions[0].reason_code == "current_text_layer_present"

    covered = replace(current, visibility="visible", extension={"use_for_current_answer": False})
    without_current = ocr_router.build_manifest(_ir(page, covered), source_rel_path="hybrid.pdf", assets=[])
    assert without_current.decisions[0].status == "selected"
    assert without_current.decisions[0].reason_code == "scan_page_render_fallback"
    assert without_current.decisions[0].page_render == {**ocr_router.PAGE_RENDER_PROFILE, "page_1_based": 1}


def test_scan_page_render_and_scan_page_image_outrank_pasted_images():
    scan_page = _element("page-1", "page")
    text_page = _element("page-2", "page", page=2)
    text = _element("text-2", "text_object", page=2, value="現行テキスト")
    scan_image = _element("scan", "image_xobject", extension={"asset_sha256": ASSET_HASH, "pixel_size": [4299, 3036]})
    pasted = _element("pasted", "picture", page=2, extension={"asset_sha256": ASSET_HASH, "pixel_size": [4299, 3036]})
    manifest = ocr_router.build_manifest(
        _ir(scan_page, text_page, text, scan_image, pasted), source_rel_path="scan.pdf", assets=[_asset()],
    )

    priorities = {item.target_evidence_id: item.priority for item in manifest.decisions if item.status == "selected"}
    assert priorities == {"scan": ocr_router.SCAN_PAGE_PRIORITY, "pasted": ocr_router.RASTER_PRIORITY_MAX}


def test_metafile_children_are_excluded_and_do_not_count_as_a_selected_page_image():
    parent_hash = hashlib.sha256(b"metafile-bytes").hexdigest()
    page = _element("page-1", "page")
    figure = _element("figure-1", "picture", extension={"asset_sha256": "sha256:" + parent_hash})
    parent = ocr_router.AssetBinding(
        asset_sha256="sha256:" + parent_hash, relative_path=parent_hash + ".emf",
        media_type="image/x-emf", raster_readable=False,
    )
    children = [
        ocr_router.AssetBinding(
            asset_sha256="sha256:" + hashlib.sha256(name.encode()).hexdigest(),
            relative_path=f"_metafile/{parent_hash}/{name}", media_type="image/png",
            pixel_size=[64, 48], raster_readable=True, parent_sha256="sha256:" + parent_hash,
        )
        for name in ("01-bitmap.png", "render.png")
    ]
    manifest = ocr_router.build_manifest(
        _ir(page, figure), source_rel_path="doc.pdf", assets=[parent, *children],
    )

    by_reason = {}
    for item in manifest.decisions:
        if item.input_kind == "asset":
            by_reason.setdefault(item.reason_code, []).append(item)
    assert set(by_reason) == {"metafile_expanded", "metafile_not_ocr"}
    assert len(by_reason["metafile_not_ocr"]) == 2
    assert {(item.status, item.priority) for items in by_reason.values() for item in items} == {("excluded", 0)}
    page_render = next(item for item in manifest.decisions if item.input_kind == "page_render")
    assert page_render.status == "selected"


def test_missing_or_unbound_asset_is_explicit_failed_binding():
    page = _element("page-1", "page")
    missing_hash = _element("picture-1", "picture")
    missing = ocr_router.build_manifest(_ir(page, missing_hash), source_rel_path="a.pdf", assets=[])
    decision = next(item for item in missing.decisions if item.input_kind == "asset")
    assert decision.status == "failed_binding"
    assert decision.reason_code == "evidence_asset_hash_missing"

    unbound = replace(missing_hash, extension={"asset_sha256": ASSET_HASH})
    manifest = ocr_router.build_manifest(_ir(page, unbound), source_rel_path="a.pdf", assets=[])
    decision = next(item for item in manifest.decisions if item.input_kind == "asset")
    assert decision.status == "failed_binding"
    assert decision.reason_code == "verified_asset_not_found"


def test_asset_inventory_hashes_bytes_and_rejects_symlink(tmp_path):
    asset = tmp_path / "screen.png"
    raw = b"\x89PNG\r\n\x1a\nimage-bytes"
    asset.write_bytes(raw)
    inventory = ocr_router.inventory_assets(tmp_path)
    assert inventory == [ocr_router.AssetBinding(
        asset_sha256="sha256:" + hashlib.sha256(raw).hexdigest(), relative_path="screen.png",
        media_type="image/png", pixel_size=None, raster_readable=True,
    )]

    link = tmp_path / "linked.png"
    try:
        link.symlink_to(asset)
    except OSError:
        pytest.skip("symlink unavailable")
    with pytest.raises(ValueError, match="symlink"):
        ocr_router.inventory_assets(tmp_path)


def test_manifest_round_trip_and_tamper_detection():
    page = _element("page-1", "page")
    manifest = ocr_router.build_manifest(_ir(page), source_rel_path="scan.pdf", assets=[])
    restored = ocr_router.from_json_str(ocr_router.to_json_str(manifest), ir=_ir(page))
    assert restored == manifest
    restored.decisions.append(replace(restored.decisions[0], route_input_id="extra"))
    assert "route_manifest_hash_mismatch" in ocr_router.validation_errors(restored)


def test_route_signature_covers_router_and_page_render_profiles(monkeypatch):
    baseline = ocr_router.ocr_route_sig_value()

    with monkeypatch.context() as patch:
        patch.setattr(ocr_router, "OCR_ROUTER_PROFILE", "evidence-raster-router-v999-test")
        assert ocr_router.ocr_route_sig_value() != baseline

    with monkeypatch.context() as patch:
        patch.setitem(ocr_router.PAGE_RENDER_PROFILE, "dpi", 300)
        assert ocr_router.ocr_route_sig_value() != baseline


def test_route_signature_drift_is_fail_closed_for_missing_or_invalid_marker(tmp_path):
    marker = tmp_path / ocr_router.OCR_ROUTE_SIG_MARKER
    assert ocr_router.ocr_route_sig_drift(tmp_path) is True

    marker.write_text("old-profile\n", encoding="utf-8")
    assert ocr_router.ocr_route_sig_drift(tmp_path) is True

    marker.write_text(ocr_router.ocr_route_sig_value() + "\n", encoding="utf-8")
    assert ocr_router.ocr_route_sig_drift(tmp_path) is False


_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 16
_WMF = b"\xd7\xcd\xc6\x9a" + b"\x00" * 16
_EMF = b"\x01\x00\x00\x00" + b"\x00" * 36 + b" EMF" + b"\x00" * 16


def test_unreadable_image_formats_are_recorded_as_excluded_without_jobs(tmp_path):
    """WMF/EMF（拡張子が.pngでも中身で判定）は記録だけ残しOCRジョブにしない。PNG/JPEGは今どおり選ぶ。"""
    files = {"a.png": _PNG, "b.jpg": _JPEG, "c.wmf": _WMF, "d.png": _EMF}
    for name, raw in files.items():
        (tmp_path / name).write_bytes(raw)
    elements = [_element("page-1", "page")] + [
        _element(
            f"pic-{name}", "picture",
            extension={"asset_sha256": "sha256:" + hashlib.sha256(raw).hexdigest()},
        )
        for name, raw in files.items()
    ]
    ir = _ir(*elements)
    manifest = ocr_router.build_manifest(
        ir, source_rel_path="doc.docx", assets=ocr_router.inventory_assets(tmp_path),
    )

    by_target = {item.target_evidence_id: item for item in manifest.decisions if item.input_kind == "asset"}
    assert by_target["pic-a.png"].status == "selected"
    assert by_target["pic-b.jpg"].status == "selected"
    for key in ("pic-c.wmf", "pic-d.png"):
        assert by_target[key].status == "excluded"
        assert by_target[key].reason_code == "unsupported_image_format"
    assert ocr_router.validation_errors(manifest, ir=ir) == []
