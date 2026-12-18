"""軽い作り直し（`refresh_rag`・`refresh_human_md`）のあと、変換結果キャッシュ（`_conv_cache`）の枠が二重に残らず、古い派生物も戻らないことを固定する。

実害: 枠が古い inode をハードリンクで持ったまま残り、鍵も当たらないので、次の全件の取り込みまでディスクを二重に食う。
"""
from __future__ import annotations

import shutil
from pathlib import Path

import openpyxl
from PIL import Image

from sherpa import worlds
from sherpa.ingest import human_md; from sherpa.ingest.derived import base as derived_base, conv_cache, convert, human_refresh, publish, refresh, sigs; from sherpa.ingest.rag_render import base, api
from tests._replace_row import offline_row


def _setup(tmp_path, monkeypatch, world_id: str, make) -> tuple[Path, Path]:
    source = tmp_path / "kb" / world_id
    source.mkdir(parents=True)
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    make(source)
    dmd = worlds.derived_md_dir(world_id)
    assert publish.build_derived(source, dmd, world_sig="s1", row=offline_row("w")).get("error") is None
    return source, dmd


def _xlsx(names):
    def make(source):
        for name in names:
            wb = openpyxl.Workbook()
            wb.active["A1"], wb.active["B1"] = "No", f"NEEDLE_{name}"
            wb.save(source / name)
    return make


def _count_conversions(monkeypatch) -> list[str]:
    calls: list[str] = []
    orig = convert._convert_with_arms
    monkeypatch.setattr(convert, "_convert_with_arms",
                        lambda path, enabled: (calls.append(Path(path).name), orig(path, enabled))[1])
    return calls


def test_light_refresh_drops_the_slot_so_no_second_copy_stays(monkeypatch, tmp_path):
    source, dmd = _setup(tmp_path, monkeypatch, "drop-ok", _xlsx(["a.xlsx", "b.xlsx"]))
    root = conv_cache._conv_cache_root_for(dmd)
    assert all(conv_cache._conv_cache_slot(root, r)[1].is_dir() for r in ("a.xlsx", "b.xlsx"))
    monkeypatch.setattr(base, "RAG_RENDERER_VERSION", str(base.RAG_RENDERER_VERSION) + "-bump")

    res = refresh.refresh_rag(source, dmd, write_rag_sig_marker=True, row=offline_row("w"))
    assert res["rag_failed"] == 0 and res["rag_generated"] == 2

    for rel in ("a.xlsx", "b.xlsx"):
        meta, content = conv_cache._conv_cache_slot(root, rel)
        assert not meta.exists() and not content.exists()      # 古い inode を持つ枠が残らない

    calls = _count_conversions(monkeypatch)
    assert publish.build_derived(source, dmd, world_sig="s1", row=offline_row("w")).get("error") is None
    assert sorted(calls) == ["a.xlsx", "b.xlsx"]               # 次の取り込みで変換し直す（変更前と同じ）


def test_failed_rel_keeps_its_slot(monkeypatch, tmp_path):
    source, dmd = _setup(tmp_path, monkeypatch, "drop-fail", _xlsx(["a.xlsx", "b.xlsx"]))
    monkeypatch.setattr(base, "RAG_RENDERER_VERSION", str(base.RAG_RENDERER_VERSION) + "-bump")
    orig = api.write_chunks_atomic

    def fail_for_a(path, chunks):
        if any("a.xlsx" in str(c) for c in chunks):
            raise OSError("disk")
        return orig(path, chunks)

    monkeypatch.setattr(api, "write_chunks_atomic", fail_for_a)
    assert refresh.refresh_rag(source, dmd, write_rag_sig_marker=True, row=offline_row("w"))["rag_failed"] == 1
    root = conv_cache._conv_cache_root_for(dmd)
    assert conv_cache._conv_cache_slot(root, "a.xlsx")[0].exists()
    assert not conv_cache._conv_cache_slot(root, "b.xlsx")[0].exists()


def test_stale_raster_md_is_not_restored_after_light_refresh(monkeypatch, tmp_path):
    def make(source):
        Image.new("RGB", (64, 64), "white").save(source / "a.png")
    orig = api.render
    tag = {"v": "OLDRENDER"}

    def render(*a, **k):
        r = orig(*a, **k)
        object.__setattr__(r, "markdown", r.markdown + "\n" + tag["v"])
        return r

    monkeypatch.setattr(api, "render", render)
    source, dmd = _setup(tmp_path, monkeypatch, "drop-raster", make)
    assert "OLDRENDER" in (dmd / "a.png.md").read_text()
    tag["v"] = "NEWRENDER"
    monkeypatch.setattr(base, "RAG_RENDERER_VERSION", str(base.RAG_RENDERER_VERSION) + "-bump")
    assert refresh.refresh_rag(source, dmd, write_rag_sig_marker=True, row=offline_row("w"))["rag_failed"] == 0
    assert publish.build_derived(source, dmd, world_sig="s2", row=offline_row("w")).get("error") is None
    assert "OLDRENDER" not in (dmd / "a.png.md").read_text()   # 古い .md が戻らない


def test_human_md_and_rag_bump_together_does_not_repeat_conversion(monkeypatch, tmp_path):
    source, dmd = _setup(tmp_path, monkeypatch, "drop-loop", _xlsx(["a.xlsx"]))
    monkeypatch.setattr(human_md, "HUMAN_MD_RENDERER_VERSION", human_md.HUMAN_MD_RENDERER_VERSION + "-bump")
    monkeypatch.setattr(base, "RAG_RENDERER_VERSION", str(base.RAG_RENDERER_VERSION) + "-bump")
    assert human_refresh.refresh_human_md(source, dmd, row=offline_row("w"))["human_md_failed"] == 0
    assert refresh.refresh_rag(source, dmd, write_rag_sig_marker=True, row=offline_row("w"))["rag_failed"] == 0
    assert publish.build_derived(source, dmd, world_sig="s2", row=offline_row("w")).get("error") is None
    assert not human_refresh.human_md_sig_drift(source, dmd)
    calls = _count_conversions(monkeypatch)
    assert publish.build_derived(source, dmd, world_sig="s2", row=offline_row("w")).get("error") is None
    assert calls == []                                          # 2 回目は枠が当たり、作り直しが繰り返されない


def test_refresh_without_version_change_keeps_matching_slots(monkeypatch, tmp_path):
    from sherpa.ingest import md_prefetch
    source, dmd = _setup(tmp_path, monkeypatch, "drop-same", _xlsx(["a.xlsx", "b.xlsx", "c.xlsx"]))
    assert sigs.drop_rag_sig_marker(dmd)                  # 版は変わらないが rag の印が無い（LLM 成形・欠落からの再構築と同じ）
    assert refresh.refresh_rag(source, dmd, write_rag_sig_marker=True, row=offline_row("w"))["rag_failed"] == 0
    _xlsx(["d.xlsx"])(source)
    monkeypatch.setattr(md_prefetch, "worker_count", lambda: 1)
    calls = _count_conversions(monkeypatch)
    assert publish.build_derived(source, dmd, world_sig="s2", row=offline_row("w")).get("error") is None
    assert calls == ["d.xlsx"]                                  # 今の版の枠は当たり、増えた 1 件だけ変換する


def test_slot_with_missing_contents_is_not_a_hit(monkeypatch, tmp_path):
    import shutil
    from sherpa.ingest import md_prefetch
    source, dmd = _setup(tmp_path, monkeypatch, "drop-partial", _xlsx(["a.xlsx"]))
    meta, content = conv_cache._conv_cache_slot(conv_cache._conv_cache_root_for(dmd), "a.xlsx")
    shutil.rmtree(content / "rag")                              # 消す途中で止まって鍵だけ残った状態
    assert meta.exists()
    monkeypatch.setattr(md_prefetch, "worker_count", lambda: 1)
    calls = _count_conversions(monkeypatch)
    assert publish.build_derived(source, dmd, world_sig="s2", row=offline_row("w")).get("error") is None
    assert calls == ["a.xlsx"]
    assert (derived_base._sibling_layer_dir(dmd, "rag") / "a.xlsx.rag.md").exists()


def test_drop_removes_the_key_first(monkeypatch, tmp_path):
    source, dmd = _setup(tmp_path, monkeypatch, "drop-order", _xlsx(["a.xlsx"]))
    root = conv_cache._conv_cache_root_for(dmd)
    meta, content = conv_cache._conv_cache_slot(root, "a.xlsx")
    seen = {}
    orig = shutil.rmtree
    monkeypatch.setattr(shutil, "rmtree",
                        lambda p, *a, **k: (seen.setdefault("key_gone_first", not meta.exists()), orig(p, *a, **k))[1])
    conv_cache._conv_cache_drop(root, "a.xlsx")
    assert seen["key_gone_first"] is True
