"""文字の層が無いスキャン PDF: OCR の入切に関わらず、失敗にせず同じ知らせを人向け MD に出す（入切で変換の出力を変えない）。

設計: docs/design/rag.md「人向け MD と RAG 正本の作り分け（マージの実際）」
"""
from __future__ import annotations

import json
import logging
import os

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

from pathlib import Path  # noqa: E402

import pytest  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from sherpa.ingest.derived import publish, evidence_build, sigs, refresh, base  # noqa: E402
from tests._replace_row import offline_row

_EXPECTED_MD = (
    "（この PDF は文字の層が無いスキャンです。画像の文字は OCR で読み取った分だけが grep で探せます。"
    "読み取りの状況は資料の画面で確かめられます。内容は原本で確認してください）\n\n"
    "## ページ 1\n\n（画像だけのページです）"
)


@pytest.fixture(autouse=True)
def _arms(monkeypatch):
    monkeypatch.setenv("SHERPA_MCP_ARMS", "ooxml,pdf_text")
    monkeypatch.setenv("SHERPA_MD_WORKERS", "1")
    monkeypatch.delenv("SHERPA_OCR_ENABLED", raising=False)


@pytest.fixture
def world(tmp_path):
    """文字の層が無い 1 ページのスキャン PDF を 1 つ置いた原本フォルダと、派生物の出力先 `(原本, md/)`。"""
    src = tmp_path / "src"
    src.mkdir()
    image = Image.new("1", (600, 400), 1)
    draw = ImageDraw.Draw(image)
    draw.rectangle((40, 40, 300, 200), outline=0, width=4)
    draw.text((60, 80), "SCAN TEXT", fill=0)
    image.save(src / "scan.pdf", "PDF")
    return src, tmp_path / "out" / "md"


def _meta(md_dir: Path) -> dict:
    return json.loads((md_dir / "scan.pdf.md.meta.json").read_text(encoding="utf-8"))


def _manifest(md_dir: Path) -> dict:
    return json.loads((md_dir.parent / "ir" / "scan.pdf.derived.json").read_text(encoding="utf-8"))


def test_scan_pdf_with_ocr_is_converted_with_notice(world):
    src, md_dir = world
    rep = publish.build_derived(src, md_dir, row=offline_row("w"))

    assert rep["failed"] == 0 and rep["conversion_failures"] == [] and rep["converted"] == 1
    assert (md_dir / "scan.pdf.md").read_text(encoding="utf-8") == _EXPECTED_MD
    meta = _meta(md_dir)
    assert meta["arm"] == "pdf_text" and meta["method"] == "pdf_scan_ocr"
    assert "text_layer=none" in meta["notes"] and "ocr_inputs=1" in meta["notes"]
    assert evidence_build.failure_notice_reason(meta) is None
    assert _manifest(md_dir)["asset_versions"]["human_md"] == sigs._current_pdf_human_md_sig()
    assert refresh.rag_sidecars_missing(src, md_dir) is False


def test_scan_pdf_without_ocr_stays_failed_and_does_not_loop(world, monkeypatch):
    monkeypatch.setenv("SHERPA_OCR_ENABLED", "0")
    src, md_dir = world
    rep = publish.build_derived(src, md_dir, row=offline_row("w"))

    assert rep["failed"] == 1 and rep["converted"] == 0
    assert rep["conversion_failures"] == [{"doc": "scan.pdf", "reason": "conversion_failed"}]
    assert not (md_dir / "scan.pdf.md").exists()
    assert _manifest(md_dir)["asset_versions"]["human_md"] == sigs._current_pdf_human_md_sig()
    assert refresh.rag_sidecars_missing(src, md_dir) is False
    assert refresh.rag_sidecars_missing(src, md_dir) is False


def test_scan_pdf_failed_before_this_version_is_rebuilt_once(world):
    """失敗として記録された旧状態（`.md` 無し・人向け MD の版の記録なし）は一度だけ作り直しの対象になり、作り直し後は繰り返さない。"""
    src, md_dir = world
    publish.build_derived(src, md_dir, row=offline_row("w"))
    (md_dir / "scan.pdf.md").unlink()
    (md_dir / "scan.pdf.md.meta.json").unlink()
    manifest_path = md_dir.parent / "ir" / "scan.pdf.derived.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("asset_versions")
    manifest["sidecars"] = [s for s in manifest["sidecars"] if not s.startswith(".md")]
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    assert refresh.rag_sidecars_missing(src, md_dir) is True
    rep = publish.build_derived(src, md_dir, row=offline_row("w"))
    assert rep["failed"] == 0 and rep["converted"] == 1
    assert refresh.rag_sidecars_missing(src, md_dir) is False


def test_second_build_restores_from_cache_whether_ocr_is_on_or_off(world, monkeypatch, caplog):
    src, md_dir = world
    publish.build_derived(src, md_dir, row=offline_row("w"))
    first = (md_dir / "scan.pdf.md").read_bytes()

    with caplog.at_level(logging.INFO, logger=base._log.name):
        rep = publish.build_derived(src, md_dir, row=offline_row("w"))
    assert rep["converted"] == 1 and rep["failed"] == 0
    assert any("キャッシュ復元" in r.getMessage() for r in caplog.records)
    assert (md_dir / "scan.pdf.md").read_bytes() == first

    monkeypatch.setenv("SHERPA_OCR_ENABLED", "0")
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=base._log.name):
        rep = publish.build_derived(src, md_dir, row=offline_row("w"))
    assert rep["failed"] == 1 and rep["converted"] == 0
    assert not any("キャッシュ復元" in r.getMessage() for r in caplog.records)
    assert not (md_dir / "scan.pdf.md").exists()

