"""部品 `sherpa.ingest.rag_render` の中の決まりと、置き場所への差し替えが読み手に届くことを確かめる。"""
from __future__ import annotations

import ast
import importlib
import pathlib

from sherpa.ingest import rag_render

_DIR = pathlib.Path(rag_render.__file__).resolve().parent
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
    assert len(homes) == 118
    loaded = {m: importlib.import_module(f"sherpa.ingest.rag_render.{m}") for m in _MODULES}
    for name, owner in homes.items():
        others = [m for m, module in loaded.items() if m != owner and name in vars(module)]
        assert not others, f"{name} が {owner} のほかに {others} にも束縛されている"


def test_version_patch_reaches_the_reader_in_finalize(monkeypatch):
    """`finalize` が chunk に書く描画の版は、置き場所（`base`）への差し替えを読む。"""
    from sherpa.ingest.rag_render import base, finalize

    source = pathlib.Path(finalize.__file__).read_text(encoding="utf-8")
    assert "base.RAG_RENDERER_VERSION" in source
    monkeypatch.setattr(base, "RAG_RENDERER_VERSION", "patched-renderer-version")
    assert finalize.base.RAG_RENDERER_VERSION == "patched-renderer-version"


def test_owner_patch_reaches_readers_outside_the_part(monkeypatch, tmp_path):
    """置き場所（`base`・`api`）への差し替えが、部品の外の読み手（派生物の署名・画像の Markdown 化）に届く。"""
    from types import SimpleNamespace

    from sherpa.ingest import raster_evidence
    from sherpa.ingest.derived import convert, sigs
    from sherpa.ingest.rag_render import api, base

    monkeypatch.setattr(base, "RAG_RENDERER_VERSION", "patched-renderer-version")
    monkeypatch.setattr(base, "RAG_CHUNKER_VERSION", "patched-chunker-version")
    sig = sigs._current_rag_sig()
    assert "renderer=patched-renderer-version;" in sig and "chunker=patched-chunker-version;" in sig
    monkeypatch.setattr(raster_evidence, "extract", lambda path: "evidence")
    monkeypatch.setattr(api, "render", lambda ir, source_name: SimpleNamespace(markdown=f"patched:{ir}:{source_name}"))
    assert convert.to_markdown(tmp_path / "a.png") == "patched:evidence:a.png"
