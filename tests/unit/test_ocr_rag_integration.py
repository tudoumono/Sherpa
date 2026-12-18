"""OCR の結果は rag.md（RAG 正本）へ入れない（grep 用の平文だけに入る）。観測の置き場に OCR の観測があっても、変換と描画は読まない。

実 OCR/実 VLM 呼び出しは一切発生しない（OCR の観測は `ocr_input.build_observation_set` を手組み engine で直接呼ぶ）。
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from sherpa.ingest import ai_observation, evidence, ocr_router, ocr_engine, ocr_input; from sherpa.ingest.derived import conv_cache, publish
from tests._replace_row import offline_row


_ROOT = Path(__file__).resolve().parents[2]
_XLSX_WITH_PICTURE = _ROOT / "fixtures" / "eval" / "deprecation_markers" / "inputs" / "DEP-XLSX-MARKERS.xlsx"


class _FakeOCREngine:
    """`ocr_input.build_observation_set` が要求する最小限の engine 属性だけを持つ（Paddle不要）。"""

    def __init__(self, *, engine_profile_hash: str | None = None):
        self.engine_profile_hash = engine_profile_hash or ocr_engine.profile_hash()
        self.model_revision = self.engine_profile_hash


def _picture_route(ir, asset_dir: Path, rel: str):
    """`tests/unit/test_ocr_worker.py::_picture_route` と同じ手法（実物 IR/asset から実 route を作る）。"""
    evidence.extract_assets(_XLSX_WITH_PICTURE, ir, asset_dir)
    manifest = ocr_router.build_manifest(
        ir, source_rel_path=rel, assets=ocr_router.inventory_assets(asset_dir))
    decision = next(item for item in manifest.decisions if item.status == "selected")
    job = {
        "id": 1, "world": "world-a", "source_rel_path": manifest.source_rel_path,
        "source_content_hash": manifest.source_content_hash,
        "route_manifest_hash": manifest.route_manifest_hash, "engine_profile_hash": ocr_engine.profile_hash(),
        "lease_token": "lease-token",
    }
    return decision, job


def _build_ocr_set(ir, rel: str, asset_dir: Path, *, confidence: float, text: str):
    """`_XLSX_WITH_PICTURE` 実物から、実 OCR/Paddle 呼び出し無しで妥当な OCR AIObservationSet を組む
    （`ocr_input.build_observation_set` をそのまま呼ぶ・engine だけ手組みの Fake）。"""
    decision, job = _picture_route(ir, asset_dir, rel)
    prepared = ocr_input.prepare_input(job, decision, source_path=_XLSX_WITH_PICTURE, asset_root=asset_dir)
    engine = _FakeOCREngine()
    prediction = ocr_engine.OCRPrediction([
        ocr_engine.EngineLine(text=text, confidence=confidence, bbox=[1, 2, 30, 40], line_id="0"),
    ])
    return ocr_input.build_observation_set(
        ir=ir, decision=decision, prepared=prepared, prediction=prediction, engine=engine,
    )


def _build_derived_with_world(monkeypatch, tmp_path, source: Path, *, world: str, arms: str = "ooxml,pdf_text"):
    monkeypatch.setenv("SHERPA_MCP_ARMS", arms)
    wd = tmp_path / "world"
    wd.mkdir()
    shutil.copy(source, wd / source.name)
    dmd = tmp_path / "derived" / "md"
    rep = publish.build_derived(wd, dmd, world=world, row=offline_row(world))
    assert not rep.get("error") and rep["rag_failed"] == 0, rep
    rag_path = dmd.parent / "rag" / f"{source.name}.rag.md"
    return rag_path.read_text(encoding="utf-8"), dmd


def test_observation_set_without_vlm_is_none(monkeypatch, tmp_path):
    from sherpa.ingest import arms as _arms
    monkeypatch.setattr(_arms, "enabled_arm_names", lambda: ["ooxml", "pdf_text"])   # visionは無効
    ir = evidence.extract(_XLSX_WITH_PICTURE)
    asset_dir = tmp_path / "assets"
    evidence.extract_assets(_XLSX_WITH_PICTURE, ir, asset_dir)
    assert conv_cache._build_observation_set(ir, "a.xlsx", asset_dir) is None


@pytest.mark.skipif(not _XLSX_WITH_PICTURE.is_file(), reason="fixture が無い環境")
def test_published_ocr_observation_is_not_merged_into_rag_md(monkeypatch, tmp_path):
    """観測の置き場に OCR の観測（`.ai_observations.jsonl`）があっても、rag.md に AI観測として入らない。"""
    monkeypatch.setattr("sherpa.store.get_system_settings", lambda **kw: {"ocr_enabled": True})
    probe_ir = evidence.extract(_XLSX_WITH_PICTURE)
    ocr_set = _build_ocr_set(probe_ir, _XLSX_WITH_PICTURE.name, tmp_path / "probe-assets",
                             confidence=0.9, text="OCRで読み取った手書き文字")
    obs_dir = tmp_path / "observations-current"
    obs_dir.mkdir(parents=True)
    (obs_dir / f"{_XLSX_WITH_PICTURE.name}.ai_observations.jsonl").write_text(
        ai_observation.to_json_str(ocr_set), encoding="utf-8")
    monkeypatch.setattr("sherpa.worlds.observation_tree_dir", lambda _w: obs_dir)

    rag, _ = _build_derived_with_world(monkeypatch, tmp_path, _XLSX_WITH_PICTURE, world="ocr-not-in-rag")
    assert "OCRで読み取った手書き文字" not in rag
    assert "AI観測生成元: paddleocr/" not in rag
