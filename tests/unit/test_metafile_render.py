"""WMF/EMF の図全体の描画（LibreOffice）は止めてある。EMF・WMF の中身は OCR で読まない。

soffice はプロセス境界（`SHERPA_SOFFICE_BIN` の偽スクリプト）で差し替える。実物は最後の 1 本だけ。
"""
from __future__ import annotations

import contextlib
import json
import os
import stat
import sys
from pathlib import Path

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import pytest  # noqa: E402

import _metafile_builders as mb  # noqa: E402
from sherpa.ingest import metafile_render, metafile_text, ocr_router; from sherpa.ingest.derived import publish  # noqa: E402
from sherpa.ingest.arms.legacy_convert import libreoffice, soffice  # noqa: E402
from tests._replace_row import offline_row

@pytest.fixture(autouse=True)
def _ocr_on(monkeypatch):
    """OCR の既定は切。この file は OCR を入れた状態の挙動を見る。"""
    monkeypatch.setattr("sherpa.store.get_system_settings", lambda **kw: {"ocr_enabled": True})


_FAKE = '''#!{python}
import os, sys, time
mode = os.environ.get("FAKE_SOFFICE_MODE", "ok")
args = sys.argv[1:]
outdir = args[args.index("--outdir") + 1]
src = args[-1]
with open(os.environ["FAKE_SOFFICE_LOG"], "a") as log:
    log.write(src + "\\n")
if mode == "fail":
    sys.exit(1)
if mode == "hang":
    time.sleep(60)
out = os.path.join(outdir, os.path.splitext(os.path.basename(src))[0] + ".png")
if mode == "bad":
    open(out, "wb").write(b"not a png")
else:
    from PIL import Image
    Image.new("RGB", (120, 80), (255, 255, 255)).save(out)
'''


@pytest.fixture
def fake_soffice(monkeypatch, tmp_path):
    script = tmp_path / "bin" / "soffice"
    script.parent.mkdir()
    script.write_text(_FAKE.format(python=sys.executable), encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "soffice.log"
    monkeypatch.setenv("SHERPA_SOFFICE_BIN", str(script))
    monkeypatch.setenv("FAKE_SOFFICE_LOG", str(log))
    return log


def _vector_emf() -> bytes:
    return mb.emf([mb.emf_exttextout_w("見出し", 10, 10)])          # ビットマップ無し・文字わずか


def _build(monkeypatch, tmp_path: Path, emf: bytes, names: tuple[str, ...] = ("a.docx",)):
    monkeypatch.setenv("SHERPA_MCP_ARMS", "ooxml,pdf_text")
    wd = tmp_path / "world"
    wd.mkdir()
    for name in names:
        (wd / name).write_bytes(mb.docx_with_media("image1.emf", emf))
    dmd = tmp_path / "derived" / "md"
    rep = publish.build_derived(wd, dmd, world="metafile-render-world", row=offline_row("metafile-render-world"))
    assert not rep.get("error") and rep["rag_failed"] == 0, rep
    return wd, dmd, rep


def _decisions(dmd: Path, name: str = "a.docx") -> list[dict]:
    route = dmd.parent / "ir" / f"{name}.ocr_route.json"
    return json.loads(route.read_text(encoding="utf-8"))["decisions"]


def _pass(dmd: Path, **kw) -> dict:
    return metafile_render.run_pass(
        [("metafile-render-world", dmd.parent)], lock=lambda _w: contextlib.nullcontext(), **kw)


def _calls(log: Path) -> int:
    return len(log.read_text().splitlines()) if log.exists() else 0


def test_build_does_not_render_the_figure_nor_record_a_render_state(monkeypatch, tmp_path, fake_soffice):
    _, dmd, _ = _build(monkeypatch, tmp_path, _vector_emf())
    assert _calls(fake_soffice) == 0
    assert not list((dmd.parent / "rag").rglob("*.render.json")) and not list((dmd.parent / "rag").rglob("render.png"))
    assert not [d for d in _decisions(dmd) if d["status"] == "selected"]


def test_figure_children_are_not_ocr_targets(monkeypatch, tmp_path, fake_soffice):
    emf = mb.emf([mb.emf_exttextout_w("見出し", 10, 10), mb.emf_stretchdibits(mb.dib(64, 48))])
    _, dmd, _ = _build(monkeypatch, tmp_path, emf)
    decisions = _decisions(dmd)
    assert {d["reason_code"] for d in decisions if d["input_kind"] == "asset"} == {
        ocr_router.METAFILE_EXPANDED, ocr_router.METAFILE_NOT_OCR}
    assert not [d for d in decisions if d["status"] == "selected"] and _calls(fake_soffice) == 0


def test_pass_does_not_render_even_a_leftover_pending_state(monkeypatch, tmp_path, fake_soffice):
    monkeypatch.setattr(metafile_text, "RENDER_ENABLED", True)           # 描画を入れていた頃の状態（pending）を作る
    _, dmd, _ = _build(monkeypatch, tmp_path, _vector_emf())
    assert list((dmd.parent / "rag").rglob("*.render.json"))
    monkeypatch.setattr(metafile_text, "RENDER_ENABLED", False)
    assert _pass(dmd) == {"rendered": 0, "failed": 0, "remaining": 0, "skipped": "render_disabled"}
    assert _calls(fake_soffice) == 0


def test_metafile_over_the_size_limit_is_recorded_with_its_reason_and_not_rendered(
        monkeypatch, tmp_path, fake_soffice):
    monkeypatch.setattr(metafile_text, "MAX_METAFILE_BYTES", 64)         # 小さな合成図を「大きすぎる」扱いにする
    _, dmd, _ = _build(monkeypatch, tmp_path, _vector_emf())
    (parent,) = [d for d in _decisions(dmd) if d["input_kind"] == "asset"]
    assert parent["status"] == "excluded" and parent["reason_code"] == ocr_router.METAFILE_TOO_LARGE
    assert "32 MiB" in parent["detail"]["message"]
    assert _pass(dmd)["rendered"] == 0 and _calls(fake_soffice) == 0


@pytest.mark.slow
@pytest.mark.skipif(not soffice.soffice_available(), reason="LibreOffice が入っていない")
def test_real_libreoffice_renders_a_synthetic_emf(monkeypatch):
    png, reason = libreoffice.render_metafile_png(_vector_emf(), "emf")
    assert reason is None and png is not None and metafile_text._valid_render(png)
