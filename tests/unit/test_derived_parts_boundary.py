"""部品 `sherpa.ingest.derived` の中の決まりと、置き場所への差し替えが読み手に届くことを確かめる。"""
from __future__ import annotations

import ast
import importlib
import pathlib

from sherpa.ingest import derived

_DIR = pathlib.Path(derived.__file__).resolve().parent
_MODULES = sorted(p.stem for p in _DIR.glob("*.py") if p.stem != "__init__")


def test_siblings_are_imported_as_modules_only():
    """部品の中のモジュールどうしは `from . import <モジュール>` で引く（値で import すると、差し替える場所が 2 つに分かれる）。"""
    for path in sorted(_DIR.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                assert node.module is None and all(a.name in _MODULES for a in node.names), f"{path.name}:{node.lineno}"


def _top_level_names(path: pathlib.Path) -> set[str]:
    out: set[str] = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            out.update(n.id for target in targets for n in ast.walk(target) if isinstance(n, ast.Name))
    return out


def test_top_level_names_have_exactly_one_home():
    """部品の最上位の名前（関数・クラス・代入）は、モジュールごとに重ならず、ほかのモジュールにも束縛されない（import で入る名前も同じ）。"""
    homes: dict[str, str] = {}
    for m in _MODULES:
        for name in _top_level_names(_DIR / f"{m}.py"):
            assert homes.setdefault(name, m) == m, f"{name} が {homes[name]} と {m} の両方にある"
    assert len(homes) == 263
    loaded = {m: importlib.import_module(f"sherpa.ingest.derived.{m}") for m in _MODULES}
    for name, owner in homes.items():
        others = [m for m, module in loaded.items() if m != owner and name in vars(module)]
        assert not others, f"{name} が {owner} のほかに {others} にも束縛されている"


def test_owner_patch_reaches_readers_inside_the_part(monkeypatch):
    """置き場所への差し替えが、部品の中の読み手に届き、戻すと元に戻る（関数・定数・import で入っていた名前）。"""
    from sherpa.ingest.derived import build_file, guards, ocr_routes, plan, publish

    publish_src = pathlib.Path(publish.__file__).read_text(encoding="utf-8")
    assert "ocr_routes.ocr_enabled()" in publish_src and "_publish_staging(staging_dir" in publish_src
    for module in (plan, build_file):
        assert "guards._XLSX_CELL_CAP" in pathlib.Path(module.__file__).read_text(encoding="utf-8")
    original = ocr_routes.ocr_enabled
    monkeypatch.setattr(ocr_routes, "ocr_enabled", lambda: "patched")
    assert publish.ocr_routes.ocr_enabled() == "patched"
    cap = guards._XLSX_CELL_CAP
    monkeypatch.setattr(guards, "_XLSX_CELL_CAP", 1)
    assert plan.guards._XLSX_CELL_CAP == 1 and build_file.guards._XLSX_CELL_CAP == 1
    swap = publish._publish_staging
    fake = object()
    monkeypatch.setattr(publish, "_publish_staging", fake)
    assert vars(publish)["_publish_staging"] is fake
    monkeypatch.undo()
    assert ocr_routes.ocr_enabled is original and guards._XLSX_CELL_CAP == cap and publish._publish_staging is swap


def test_owner_patch_reaches_readers_outside_the_part(monkeypatch):
    """置き場所への差し替えが、部品の外の読み手（索引の古さの判定・人向け MD の作り直し・1 ファイルの変換の前の確かめ・
    道具でしか読めない資料の判定）に届く（関数・定数）。"""
    from sherpa.es import freshness
    from sherpa.ingest import human_md_refresh, source_guard
    from sherpa.ingest.derived import arms_state, base, human_refresh, publish
    from sherpa.providers.codex import call_log

    monkeypatch.setattr(arms_state, "_current_arms_sig", lambda: "arms-patched")
    assert freshness._arms_config_sig() == "arms-patched"
    monkeypatch.setattr(human_refresh, "human_md_sig_drift", lambda wd, dmd, world=None: True)
    monkeypatch.setattr(human_refresh, "refresh_human_md", lambda wd, dmd, row, world=None: {"human_md_failed": 2})
    assert human_md_refresh.refresh_human_md_drift("wd", "dmd", "w", row=None) == (True, "human_md_refresh_failed:2")
    monkeypatch.setattr(source_guard, "read_ok", lambda row, rel: True)
    monkeypatch.setattr(publish, "derive_one", lambda *a, **k: {"patched": True})
    assert source_guard.derive_one("wd", "d", pathlib.Path("x.docx"), "x.docx", row=None) == {"patched": True}
    monkeypatch.setattr(base, "OFFICE_EXT", {".zzz"})
    assert call_log._tool_only_doc("a.zzz") and not call_log._tool_only_doc("a.docx")


def test_the_logger_has_one_home():
    """ロガーの置き場所は 1 つ（`base._log`）。ほかのモジュールは束縛しない。"""
    from sherpa.ingest.derived import base

    assert base._log.name == "sherpa.ingest.convert"
    assert [m for m in _MODULES if m != "base" and "_log" in vars(importlib.import_module(f"sherpa.ingest.derived.{m}"))] == []
