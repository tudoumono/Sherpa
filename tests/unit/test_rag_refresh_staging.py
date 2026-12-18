"""RAG 表現の作り直し（`refresh_rag`）が、一時の置き場に用意した中身を見える名前へ移しきることを確かめる。名前は架空。"""
from __future__ import annotations

import shutil
from pathlib import Path

import openpyxl

from sherpa import worlds
from sherpa.ingest.derived import publish, refresh
from sherpa.ingest.rag_render import base
from tests._replace_row import offline_row

SUB_DOC = "sub/c.xlsx"


def _setup(tmp_path, monkeypatch, world_id: str) -> tuple[Path, Path]:
    source = tmp_path / "kb" / world_id
    (source / "sub").mkdir(parents=True)
    wb = openpyxl.Workbook()
    wb.active["A1"], wb.active["B1"] = "No", "架空の本文"
    wb.save(source / SUB_DOC)
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    dmd = worlds.derived_md_dir(world_id)
    assert publish.build_derived(source, dmd, world_sig="s1", row=offline_row("w")).get("error") is None
    monkeypatch.setattr(base, "RAG_RENDERER_VERSION", str(base.RAG_RENDERER_VERSION) + "-bump")
    return source, dmd


def test_a_document_under_a_folder_missing_from_the_rag_layer_is_rebuilt(monkeypatch, tmp_path):
    source, dmd = _setup(tmp_path, monkeypatch, "staging-sub")
    rag = dmd.parent / "rag"
    shutil.rmtree(rag / "sub")

    res = refresh.refresh_rag(source, dmd, write_rag_sig_marker=True, row=offline_row("w"))

    assert res["rag_failed"] == 0 and res["rag_generated"] == 1, res
    assert "架空の本文" in (rag / (SUB_DOC + ".rag.md")).read_text(encoding="utf-8")
    assert (rag / (SUB_DOC + ".rag_chunks.jsonl")).stat().st_size > 0


def test_a_staging_place_left_by_a_killed_run_is_removed_at_the_start_of_the_next_rebuild(monkeypatch, tmp_path):
    source, dmd = _setup(tmp_path, monkeypatch, "staging-left")
    staging = dmd.parent / ".rag-staging"
    for name in ("1-left", "2-left"):
        (staging / name / "assets").mkdir(parents=True)
        (staging / name / "rag").write_text("途中の中身", encoding="utf-8")

    assert refresh.refresh_rag(source, dmd, write_rag_sig_marker=True, row=offline_row("w"))["rag_failed"] == 0
    assert not staging.exists() or not any(staging.iterdir())
