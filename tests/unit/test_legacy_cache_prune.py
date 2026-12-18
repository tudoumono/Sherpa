"""旧形式の変換キャッシュ（`legacy_convert.cache`・`derived/{world}/_legacy_cache`）の剪定の単体テスト。

資料フォルダ全体の作り直しで走査を全部読めたときだけ、原本の無くなった分を消すこと（展開済みのアーカイブの中身は残すこと）、
読めなかったフォルダがあるときは何も消さないことを、偽 soffice で確かめる。
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from sherpa import scope_infer
from sherpa.ingest.derived import publish
from tests._replace_row import offline_row
from test_legacy_prefetch import _install


def _write(root: Path, rel: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\xd0\xcf\x11\xe0 " + rel.encode())
    return p


def _cached(tmp_path: Path) -> set[str]:
    root = tmp_path / "d" / "w" / "_legacy_cache"
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()} if root.is_dir() else set()


def _build(src: Path, tmp_path: Path, **kw) -> dict:
    return publish.build_derived(src, tmp_path / "d" / "w" / "md", row=offline_row("w"), world="w", **kw)


@pytest.fixture
def world(tmp_path, monkeypatch):
    _install(tmp_path, monkeypatch, workers="0")
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "d"))
    src = tmp_path / "src"
    for rel in ("残す.doc", "消す.xls", "下/奥.ppt"):
        _write(src, rel)
    return src


def test_full_walk_drops_cache_of_originals_that_are_gone(tmp_path, world):
    _build(world, tmp_path)
    assert _cached(tmp_path) == {"残す.doc.docx", "残す.doc.docx.key", "消す.xls.xlsx", "消す.xls.xlsx.key",
                                 "下/奥.ppt.pptx", "下/奥.ppt.pptx.key"}
    (world / "消す.xls").unlink()
    (world / "下" / "奥.ppt").unlink()
    _build(world, tmp_path)
    assert _cached(tmp_path) == {"残す.doc.docx", "残す.doc.docx.key"}


def test_expanded_archive_entries_are_kept(tmp_path, world):
    """展開済みのアーカイブの中身（`archives_dir` の下）も今ある原本として照らし合わせる。"""
    _write(tmp_path / "d" / "w" / "archives", "束.zip/中.doc")
    _build(world, tmp_path)
    assert "束.zip/中.doc.docx" in _cached(tmp_path)
    (world / "消す.xls").unlink()
    _build(world, tmp_path)
    got = _cached(tmp_path)
    assert {"束.zip/中.doc.docx", "束.zip/中.doc.docx.key"} <= got and "消す.xls.xlsx" not in got


@pytest.mark.skipif(os.geteuid() == 0, reason="root は読めないフォルダを作れない")
@pytest.mark.parametrize("snapshot", [False, True], ids=["walk", "snapshot"])
def test_unreadable_folder_keeps_every_cache_entry(tmp_path, world, snapshot):
    """走査で読めなかったフォルダがあるときは、原本が無くなった分も含めて何も消さない。"""
    _build(world, tmp_path)
    before = _cached(tmp_path)
    (world / "消す.xls").unlink()
    hidden = world / "下"
    hidden.chmod(0)
    try:
        walk = None
        if snapshot:
            skipped: dict = {}
            files = list(scope_infer.safe_files(world, skipped=skipped))
            walk = scope_infer.WalkSnapshot.from_walk(world, files, skipped)
            assert not walk.complete
        _build(world, tmp_path, walk=walk)
    finally:
        hidden.chmod(0o755)
    assert _cached(tmp_path) == before

