"""`test_ocr_forget.py` の土台（OCR を入れて登録した資料フォルダ・展開の回と仕事の流し方・数え方）。test_ 接頭辞でないので収集されない。
差し替えるのは OCR のエンジン（外部の境界）だけ。名前は架空。"""
from __future__ import annotations

import pathlib
import shutil
import tempfile
from pathlib import Path

import openpyxl
import pytest

from sherpa import app_version, store, worlds
from sherpa.es import base as es_base
from sherpa.ingest import (background, derived_generation, ingest_worker, ocr_engine, ocr_input, ocr_text,
                           ocr_publish, ocr_worker)
from sherpa.store import db, ocr_documents

W = "test_ocr_forget"
PIC, PIC2, OTHER = "pic.xlsx", "pic_copy.xlsx", "other.xlsx"
OK = ("auto_published", "auto_published_with_flags")
_XLSX_WITH_PICTURE = (pathlib.Path(__file__).resolve().parents[2]
                      / "fixtures" / "eval" / "deprecation_markers" / "inputs" / "DEP-XLSX-MARKERS.xlsx")


class _Engine:
    """OCR のエンジン（外部の境界）の代わり。どの画像も同じ 1 行を読んだことにする。"""
    engine_profile_hash = ocr_engine.profile_hash()
    model_revision = ocr_engine.profile_hash()

    def predict(self, image_bytes: bytes, *, media_type: str) -> ocr_engine.OCRPrediction:
        return ocr_engine.OCRPrediction([ocr_engine.EngineLine(text="架空の読み取り", confidence=0.9, bbox=[1, 2, 30, 40], line_id="0")])


def _ir_root() -> Path:
    return derived_generation.active_ir_dir(worlds.derived_dir(W))


def _load_ir(job: dict):
    return ocr_input.read_evidence_cached(_ir_root().joinpath(*Path(job["source_rel_path"] + ".evidence.json").parts))


def _is_current(job: dict) -> bool:
    try:
        return _load_ir(job).source.content_hash == job["source_content_hash"]
    except (OSError, ValueError):
        return False


def _publish(document: dict) -> None:
    ocr_publish.publish_document(document, observation_root=worlds.observation_dir(W), load_ir=_load_ir)


def _expand() -> str:
    """積まれた展開の回を 1 つ流す（製品の worker と同じ片付けを渡す）。"""
    return ocr_worker.run_refresh_once(
        "forget-test", engine_profile_hash=ocr_engine.profile_hash(),
        canonical_is_current=lambda w, g: derived_generation.active_generation_id(worlds.derived_dir(w)) == g,
        resolve_generation_root=lambda w, g: _ir_root(), publish_document=_publish,
        tidy=True).status


def _read_all() -> None:
    """積まれた OCR の仕事を全部読み、公開する。"""
    while ocr_worker.run_once(
            "forget-test", engine=_Engine(), job_is_current=_is_current, load_ir=_load_ir,
            resolve_source=lambda job: Path(worlds.world_dir(W)) / job["source_rel_path"],
            resolve_asset_root=lambda job: derived_generation.active_rag_dir(worlds.derived_dir(W)).joinpath(
                *Path(job["source_rel_path"] + ".assets").parts),
            publish_document=_publish).status != "idle":
        pass


def _update() -> None:
    run_id, _ = background.submit(W, "refresh", "{}")
    assert ingest_worker.process_one("forget-test", app_version.current())
    with db._connect() as c:
        assert c.execute("SELECT status FROM ingest_runs WHERE id=%s", (run_id,)).fetchone()["status"] in OK


def _tracked(rel: str) -> dict:
    with db._connect() as c:
        return {t: c.execute(f"SELECT count(*) AS n FROM ocr_{t} WHERE world=%s AND source_rel_path=%s", (W, rel)).fetchone()["n"]
                for t in ("documents", "jobs")}


def _observation(rel: str) -> Path:
    """その文書の grep 用の OCR の平文。"""
    return ocr_text.document_path(ocr_text.tree_dir(worlds.observation_dir(W)), rel)


def _workbook(path: Path, text: str) -> None:
    wb = openpyxl.Workbook()
    wb.active["A1"] = text
    wb.save(path)


def _kept(rel: str) -> None:
    assert _tracked(rel)["documents"] == 1 and _observation(rel).is_file()


def _cache_count() -> int:
    with db._connect() as c:
        return c.execute("SELECT count(*) AS n FROM ocr_result_cache WHERE world=%s", (W,)).fetchone()["n"]


def _unpublished() -> list:
    return [d["source_rel_path"] for d in ocr_documents.list_unpublished_documents(engine_profile_hash=ocr_engine.profile_hash())
            if d["world"] == W]


@pytest.fixture
def ocr_world(monkeypatch, tmp_path):
    """図を含む Excel（2 つの名前）とほかの Excel を、OCR を入れて登録した資料フォルダ。最初の展開まで済ませる。"""
    if not _XLSX_WITH_PICTURE.is_file() or not es_base.available():
        pytest.skip("fixture が無い環境か ES 未起動")
    from _world_setup import driver
    try:
        store.init_schema()
        drv = driver()
        drv.verify_connectivity()
    except Exception as e:
        pytest.skip(f"Postgres/Neo4j 未接続: {type(e).__name__}")
    monkeypatch.setenv("SHERPA_OBSERVATION_DIR", str(tmp_path / "observations"))
    monkeypatch.delenv("SHERPA_OCR_ENABLED", raising=False)
    store.set_system_settings(None, {"ocr_enabled": True})
    root = pathlib.Path(tempfile.mkdtemp())
    for name in (PIC, PIC2):
        shutil.copy(_XLSX_WITH_PICTURE, root / name)
    _workbook(root / OTHER, "ほかの資料")
    try:
        assert worlds.register(W, str(root.resolve()))["status"] in OK
        assert _expand() == "refresh_completed"
        assert _tracked(PIC)["jobs"] > 0
        yield root
    finally:
        store.set_system_settings(None, {"ocr_enabled": None})
        try:
            worlds.delete(W)
        except Exception:
            pass
        from sherpa.publication import state
        state.clear(W)
        store.delete_world_row(W)
        with db._connect() as c:
            for table in ("ocr_documents", "ocr_jobs", "ocr_result_cache", "ocr_refresh_runs"):
                c.execute(f"DELETE FROM {table} WHERE world=%s", (W,))
            c.execute("DELETE FROM ingest_runs WHERE version=%s", (W,))
        with drv.session() as s:
            s.run("MATCH (n:Entity {world_id:$w}) DETACH DELETE n", w=W)
        drv.close()
        shutil.rmtree(root, ignore_errors=True)
