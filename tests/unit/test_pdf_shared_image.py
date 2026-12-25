"""PDF の使い回し画像を、配置のたびに復号し直さないことの回帰試験。
設計: docs/design/rag.md「取り込みのアーム」
"""
from __future__ import annotations

import hashlib
import io

import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from sherpa.ingest import evidence
from sherpa.ingest.evidence import api, pdf_xobject

_COLORS = ("red", "blue")


def _pdf(path, page_images):
    """page_images[i] = i ページ目に /Im0 として置く画像の番号。"""
    writer = PdfWriter()
    refs = []
    for color in _COLORS:
        buffer = io.BytesIO()
        Image.new("RGB", (12, 8), color).save(buffer, "PDF")
        source = PdfReader(buffer).pages[0]["/Resources"]["/XObject"]
        refs.append(next(iter(source.values())).get_object().clone(writer).indirect_reference)
    for number in page_images:
        page = writer.add_blank_page(width=200, height=200)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): refs[number]})})
        stream = DecodedStreamObject()
        stream.set_data(b"q 40 0 0 20 10 10 cm /Im0 Do Q")
        page[NameObject("/Contents")] = writer._add_object(stream)
    writer.write(str(path))
    return path


def _images(ir):
    return [element for element in ir.elements if element.type == "image_xobject"]


@pytest.fixture
def decodes(monkeypatch):
    calls = []
    real = pdf_xobject._pdf_image_payload

    def counted(xobject, name):
        calls.append(name)
        return real(xobject, name)

    monkeypatch.setattr(pdf_xobject, "_pdf_image_payload", counted)
    monkeypatch.setattr(api, "_pdf_image_payload", counted)
    return calls


def test_shared_image_is_decoded_once_and_every_placement_is_kept(tmp_path, decodes):
    pdf = _pdf(tmp_path / "shared.pdf", [0, 0, 0, 0])

    ir = evidence.extract(pdf)
    assert len(decodes) == 1
    images = _images(ir)
    assert [element.locator.page for element in images] == [1, 2, 3, 4]
    assert len({element.extension["asset_sha256"] for element in images}) == 1
    assert all(element.extension["pixel_size"] == [12, 8] for element in images)

    decodes.clear()
    written = evidence.extract_assets(pdf, ir, tmp_path / "assets")
    assert len(decodes) == 1
    assert [hashlib.sha256(path.read_bytes()).hexdigest() for path in written] == \
        [images[0].extension["asset_sha256"]]


def test_different_images_with_the_same_name_are_not_mixed_up(tmp_path):
    pdf = _pdf(tmp_path / "mixed.pdf", [0, 1, 0])

    ir = evidence.extract(pdf)
    first, second, third = [element.extension["asset_sha256"] for element in _images(ir)]
    assert first == third != second
    assert len(evidence.extract_assets(pdf, ir, tmp_path / "assets")) == 2


def test_hash_mismatch_is_still_reported_for_an_already_verified_image(tmp_path):
    pdf = _pdf(tmp_path / "shared.pdf", [0, 0, 0])
    ir = evidence.extract(pdf)
    _images(ir)[1].extension["asset_sha256"] = "0" * 64

    skipped = []
    assert len(evidence.extract_assets(pdf, ir, tmp_path / "assets", skipped=skipped)) == 1
    assert [(item["page"], item["reason"]) for item in skipped] == [(2, "hash_mismatch")]


def test_decode_failure_is_reported_per_page_and_does_not_stick(tmp_path, monkeypatch):
    pdf = _pdf(tmp_path / "shared.pdf", [0, 0, 0])
    real = pdf_xobject._pdf_image_payload
    outcomes = iter([False, True])

    def fail_first(xobject, name):
        if not next(outcomes):
            raise ValueError("broken")
        return real(xobject, name)

    monkeypatch.setattr(pdf_xobject, "_pdf_image_payload", fail_first)
    ir = evidence.extract(pdf)
    failed = [item for item in ir.coverage if item.reason_code == "image_decode_failed"]
    assert [item.locator.page for item in failed] == [1]
    assert [element.locator.page for element in _images(ir)] == [2, 3]
