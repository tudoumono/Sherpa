"""`sherpa/ingest/ocr_router.py::build_manifest` の出力の固定のケース（合成の Evidence IR と資産の一覧から作る）。

`to_json_str` の全文と、鍵の挿入順を保った決定の列（`to_json_str` は鍵を並べ替えるので、こちらで `detail` の鍵の順を見る）を持つ。
"""
from __future__ import annotations

import hashlib
from dataclasses import asdict


def _mods():
    from sherpa.ingest import evidence_ir, ocr_router
    return evidence_ir, ocr_router


def targets():
    return [_mods()[1]]


def _h(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


SOURCE = "sha256:" + _h("source-document")
IMG_A, IMG_B, IMG_C = _h("image-a"), _h("image-b"), _h("image-c")
META = _h("metafile-parent")
CHILD_1, CHILD_2 = _h("metafile-child-1"), _h("metafile-child-2")


def _el(element_id, element_type, *, page=1, part=None, order=1, value=None, extension=None,
        visibility="visible"):
    evidence_ir, _ = _mods()
    return evidence_ir.EvidenceElement(
        element_id=element_id, type=element_type, parent_id=None, order=order, value=value,
        locator=evidence_ir.Locator(part=part or f"page:{page}", page=page), coverage_id="coverage-1",
        visibility=visibility, extension=extension or {},
    )


def _ir(elements, *, content_hash=SOURCE):
    evidence_ir, _ = _mods()
    return evidence_ir.EvidenceIR(
        schema_version=evidence_ir.EVIDENCE_IR_SCHEMA_VERSION,
        parser_profile=evidence_ir.EVIDENCE_PARSER_PROFILE,
        source=evidence_ir.EvidenceSource(file_type="pdf", content_hash=content_hash),
        elements=list(elements), coverage=[],
    )


def _asset(digest, rel, media_type="image/png", **kw):
    _, ocr_router = _mods()
    return ocr_router.AssetBinding(asset_sha256=digest, relative_path=rel, media_type=media_type, **kw)


def _run(elements, assets, *, source_rel_path="docs/sample.pdf", content_hash=SOURCE):
    def case(tmp):
        _, ocr_router = _mods()
        manifest = ocr_router.build_manifest(_ir(elements(), content_hash=content_hash),
                                             source_rel_path=source_rel_path, assets=assets())
        return {"json": ocr_router.to_json_str(manifest), "decisions": [asdict(d) for d in manifest.decisions]}
    return case


def _readable_image():
    return [_el("page-1", "page"),
            _el("pic-1", "picture", extension={"asset_sha256": "sha256:" + IMG_A, "pixel_size": [640, 480],
                                               "relationship_id": "rId1", "target_mode": ""}),
            _el("pic-small", "image", order=2, extension={"asset_sha256": IMG_B, "pixel_size": [16, 64]},
                visibility="hidden")]


def _two_assets():
    return [_el("shape-1", "shape", extension={
        "asset_role": "shape_fill",
        "assets": [{"asset_sha256": IMG_A, "relationship_id": "rId7", "vml_element": "v:fill"},
                   "not-a-dict",
                   {"asset_role": "picture_content", "asset_sha256": IMG_B, "binding_status": "bound",
                    "relationship_attribute": "r:embed", "relationship_type": "image"}]}),
        _el("shape-plain", "shape", order=2, extension={"note": "no raster"}),
        _el("shape-roles", "shape", order=3, extension={"assets": [{"asset_role": "outline", "asset_sha256": IMG_C}]})]


def _hash_missing():
    return [_el("pic-none", "picture"),
            _el("pic-bad", "standalone_image", order=2, extension={"asset_sha256": "sha256:xyz"}),
            _el("pic-int", "image_xobject", order=3, extension={"asset_sha256": 12345}),
            _el("fill-empty", "shape", order=4, extension={"asset_role": "shape_fill", "assets": []})]


def _external():
    return [_el("pic-ext", "picture", extension={
        "binding_status": "external_reference", "target_mode": "External",
        "external_target_sha256": "sha256:" + _h("url"), "relationship_id": "rId9", "relationship_type": None}),
        _el("pic-ext-hash", "picture", order=2, extension={
            "binding_status": "external_reference", "asset_sha256": " SHA256:" + IMG_C.upper() + " "})]


def _not_bound():
    return [_el("pic-missing", "picture", extension={"asset_sha256": " SHA256:" + IMG_C.upper() + " "}),
            _el("pic-other", "image_fill", order=2, extension={"asset_sha256": IMG_A})]


_STATES = [None, "rendered_unapplied", "too_large", "unavailable", "pending", "failed:timeout"]


def _formats_elements():
    return [_el(f"meta-{i}", "picture", order=i, extension={"asset_sha256": _h(f"meta-{i}")})
            for i in range(len(_STATES))] + [
        _el("raw-binary", "picture", order=9, extension={"asset_sha256": _h("raw-binary")})]


def _formats_assets():
    out = [_asset(_h(f"meta-{i}"), f"m{i}.wmf", "image/x-wmf", raster_readable=False, render_state=state)
           for i, state in enumerate(_STATES)]
    out.append(_asset(_h("raw-binary"), "raw.bin", "application/octet-stream"))
    return out


def _metafile_elements():
    return [_el("page-1", "page"), _el("page-2", "page", page=2),
            _el("fig-1", "picture", extension={"asset_sha256": META, "pixel_size": [800, 600]}),
            _el("fig-2", "picture", page=2, part="page:2", extension={"asset_sha256": META}, visibility="hidden")]


def _metafile_assets(state):
    def assets():
        return [
            _asset(META, "fig.emf", "image/x-emf", raster_readable=False, render_state=state),
            _asset(CHILD_2, f"_metafile/{META}/render.png", pixel_size=[1600, 1200], parent_sha256=META),
            _asset("sha256:" + CHILD_1, f"_metafile/{META}/0001.png", pixel_size=[12, 12],
                   parent_sha256="sha256:" + META),
            _asset(CHILD_1, f"_metafile/{META}/0000.png", pixel_size=[12, 12], parent_sha256=META),
        ]
    return assets


def _metafile_second_asset():
    return [_el("page-1", "page"),
            _el("shape-meta", "shape", extension={"asset_role": "shape_fill", "assets": [
                {"asset_sha256": IMG_A}, {"asset_sha256": META, "relationship_id": "rId2"}]})]


def _unreadable_on_page():
    return [_el("page-1", "page"), _el("page-2", "page", page=2),
            _el("meta-on-page", "picture", extension={"asset_sha256": _h("meta-0")}),
            _el("missing-on-page", "picture", page=2, extension={"asset_sha256": IMG_C})]


def _same_hash_assets(reverse):
    def assets():
        items = [_asset(IMG_A, "b/second.png", pixel_size=[1, 1]), _asset(IMG_A, "a/first.png", pixel_size=[2, 2]),
                 _asset(IMG_A, "c/third.png")]
        return list(reversed(items)) if reverse else items
    return assets


def _single_pic():
    return [_el("pic-1", "picture", extension={"asset_sha256": IMG_A})]


def _pixel_elements():
    return [_el("p-list", "picture", extension={"asset_sha256": IMG_A, "pixel_size": [10, 20]}),
            _el("p-three", "picture", order=2, extension={"asset_sha256": IMG_A, "pixel_size": [1, 2, 3]}),
            _el("p-tuple", "picture", order=3, extension={"asset_sha256": IMG_A, "pixel_size": "10x20"}),
            _el("p-none", "picture", order=4, extension={"asset_sha256": IMG_B})]


def _pages_elements():
    return [_el("page-3", "page", page=3), _el("page-1", "page"), _el("page-2", "page", page=2),
            _el("page-4", "page", page=4), _el("page-5", "page", page=5), _el("page-x", "page", page=None),
            _el("pic-1", "picture", extension={"asset_sha256": IMG_A}),
            _el("pic-nopage", "picture", page=None, part="body", extension={"asset_sha256": IMG_B}),
            _el("t2", "text_object", page=2, value="本文があります"),
            _el("t3-hidden", "positioned_text", page=3, value="隠れた文字", visibility="hidden"),
            _el("t3-blank", "cell", page=3, value="   "),
            _el("t4-old", "text_object", page=4, value="古い文字", extension={"use_for_current_answer": False}),
            _el("t5-other", "caption", page=5, value="見出し"),
            _el("t1", "text_object", page=1, value="画像と本文が両方あるページ")]


def _order_elements():
    return [_el("z-last", "picture", part="part:b", order=1, extension={"asset_sha256": IMG_A}),
            _el("b-mid", "picture", part="part:a", order=2, extension={"asset_sha256": IMG_B}),
            _el("a-first", "picture", part="part:a", order=2, extension={"asset_sha256": IMG_C}),
            _el("c-zero", "picture", part="part:a", order=0, extension={"asset_sha256": IMG_A})]


def _readable_assets():
    return [_asset(IMG_A, "a.png", pixel_size=[5, 5]), _asset(IMG_B, "b.jpg", "image/jpeg; charset=binary"),
            _asset(IMG_C, "c.dat", "application/octet-stream", raster_readable=True)]


CASES = {
    "readable_image": _run(_readable_image, _readable_assets),
    "two_assets_in_one_element": _run(_two_assets, _readable_assets),
    "hash_missing": _run(_hash_missing, _readable_assets),
    "external_reference": _run(_external, list),
    "binding_not_found": _run(_not_bound, lambda: [_asset(IMG_B, "b.png")]),
    "unreadable_formats_by_state": _run(_formats_elements, _formats_assets),
    "metafile_two_children": _run(_metafile_elements, _metafile_assets(None)),
    "metafile_two_children_pending": _run(_metafile_elements, _metafile_assets("pending")),
    "metafile_two_children_failed": _run(_metafile_elements, _metafile_assets("failed:crash")),
    "metafile_as_second_asset": _run(_metafile_second_asset, lambda: _readable_assets() + _metafile_assets(None)()),
    "unreadable_image_keeps_page_render": _run(_unreadable_on_page, _formats_assets),
    "same_hash_paths_in_order": _run(_single_pic, _same_hash_assets(False)),
    "same_hash_paths_reversed": _run(_single_pic, _same_hash_assets(True)),
    "pixel_size_inherited": _run(_pixel_elements, lambda: [_asset(IMG_A, "a.png", pixel_size=[7, 8]),
                                                           _asset(IMG_B, "b.png")]),
    "page_render": _run(_pages_elements, _readable_assets),
    "element_order": _run(_order_elements, _readable_assets),
    "source_rel_normalized": _run(_single_pic, _readable_assets, source_rel_path="docs\\sub\\file.pdf",
                                  content_hash=SOURCE.upper().replace("SHA256:", "")),
    "no_elements": _run(list, list),
    "raises_source_rel_path": _run(_single_pic, lambda: [_asset("bad", "a.png")], source_rel_path="../escape.pdf"),
    "raises_binding_hash": _run(_single_pic, lambda: [_asset(IMG_A, "a.png"), _asset("sha256:nothex", "../b.png")]),
    "raises_binding_path": _run(_single_pic, lambda: [_asset(IMG_A, "/abs/a.png")]),
    "raises_parent_hash": _run(_single_pic, lambda: [_asset(IMG_A, "a.png"),
                                                     _asset(IMG_B, "child.png", parent_sha256="sha256:short")]),
    "raises_source_content_hash": _run(_single_pic, _readable_assets, content_hash="not-a-hash"),
    "raises_duplicate_route": _run(lambda: _single_pic() + _single_pic(), _readable_assets),
}
