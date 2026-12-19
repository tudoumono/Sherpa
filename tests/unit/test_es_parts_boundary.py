"""部品 `sherpa.es` の中の決まりと、置き場所への差し替えが読み手に届くことを確かめる。"""
from __future__ import annotations

import ast
import importlib
import pathlib

from sherpa import es, module_entrance
from sherpa import scope_sel

_ES_DIR = pathlib.Path(es.__file__).resolve().parent
_MODULES = sorted(p.stem for p in _ES_DIR.glob("*.py") if p.stem != "__init__")


def test_siblings_are_imported_as_modules_only():
    """部品の中のモジュールどうしは `from . import <モジュール>` で引く（値で import すると、差し替える場所が 2 つに分かれる）。"""
    modules = {p.stem for p in _ES_DIR.glob("*.py")}
    for path in sorted(_ES_DIR.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                assert node.module is None and all(a.name in modules for a in node.names), f"{path.name}:{node.lineno}"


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
    """部品の最上位の名前（関数・クラス・代入）は、モジュールごとに重ならず、ほかのモジュールにも束縛されない（import で入る名前も同じ）。
    ロガー `_log` だけは doc_replace も同じロガーを持つ（`test_loggers_have_one_home`）。"""
    homes: dict[str, str] = {}
    for m in _MODULES:
        for name in _top_level_names(_ES_DIR / f"{m}.py") - ({"_log"} if m == "doc_replace" else set()):
            assert homes.setdefault(name, m) == m, f"{name} が {homes[name]} と {m} の両方にある"
    assert len(homes) == 345
    loaded = {m: importlib.import_module(f"sherpa.es.{m}") for m in _MODULES}
    for name, owner in homes.items():
        others = [m for m, module in loaded.items() if m != owner and name in vars(module) and (m, name) != ("doc_replace", "_log")]
        assert not others, f"{name} が {owner} のほかに {others} にも束縛されている"


def test_owner_patch_reaches_readers_inside_the_part(monkeypatch):
    """置き場所への差し替えと素の代入が、部品の中の読み手に届き、戻すと元に戻る。"""
    from sherpa.es import base, indices

    original = base._req
    monkeypatch.setattr(base, "_req", lambda *a, **k: {"count": 7})
    assert indices.count("w") == 7 and base._req is not original
    monkeypatch.undo()
    assert base._req is original
    base._req = fake = lambda *a, **k: {"count": 9}
    try:
        assert indices.count("w") == 9 and base._req is fake
    finally:
        base._req = original


def test_owner_patch_reaches_readers_outside_the_part(monkeypatch):
    """置き場所への差し替えが、部品の外の読み手（道具の振り分け・道具の一覧・道具の有無・検索の束ね・埋め込みの次元の見積もり・
    ベクトルの足し直し）に届く（関数）。"""
    from sherpa import agentic_search, disk_estimate, embeddings, mcp_server, tool_dispatch
    from sherpa.es import base, indices, missing_vectors, reading, search
    from sherpa.ingest.runs import es_step
    from sherpa.parts.read import fused_search

    monkeypatch.setattr(reading, "one_index", lambda world, call: ("one_index", world))
    assert tool_dispatch.run_tool("es_search", {}, "w", scope_sel.ALL) == ("one_index", "w")
    monkeypatch.setattr(base, "available", lambda: True)
    monkeypatch.setattr(agentic_search, "_graph_available", lambda: False)
    monkeypatch.setitem(agentic_search._tools_availability_cache, "data", None)
    monkeypatch.setitem(agentic_search._tools_availability_cache, "at", 0.0)
    assert agentic_search.tool_availability(force=True)["fulltext"] is True
    assert "es_search" in [d["name"] for d in mcp_server._tool_defs()]
    monkeypatch.setattr(search, "search", lambda world, q, **kw: ([], "bm25-patched"))
    monkeypatch.setattr(search, "search_knn_only", lambda world, q, **kw: ([], "knn-patched"))
    assert fused_search._search_keyword("w", "q", None, 5, {}) == ([], "bm25-patched")
    assert fused_search._search_vector("w", "q", None, 5, {}) == ([], "knn-patched")
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    monkeypatch.setattr(embeddings, "cfg", lambda *a, **k: {"provider": "p", "model": "m"})
    monkeypatch.setattr(indices, "_index_meta", lambda world: {"embed_provider": "p", "embed_model": "m", "dim": 7})
    assert disk_estimate._embed_dim("w") == (7, True)
    monkeypatch.setattr(missing_vectors, "fill_missing_vectors", lambda world, ingest_no: {"filled": ingest_no})
    assert es_step._fill_missing_vectors_step("w", 3) == {"filled": 3}


def test_names_imported_under_an_alias_are_patched_at_the_importing_module(monkeypatch):
    """別名で import した名前（`_activate_index` など）は、取り込んだモジュールへの差し替えが読み手に届き、定義の場所は変わらない。"""
    from sherpa import es_publish
    from sherpa.es import build

    assert "_activate_index(world, new_idx" in pathlib.Path(build.__file__).read_text(encoding="utf-8")
    fake = object()
    monkeypatch.setattr(build, "_activate_index", fake)
    assert vars(build)["_activate_index"] is fake and es_publish.activate_index is not fake


def test_loggers_have_one_home():
    """ロガーの置き場所は base（`_log`・`_embed_log`）。doc_replace の `_log` は同じロガーで、ほかのモジュールは束縛しない。"""
    from sherpa.es import base, doc_replace

    assert base._log.name == "sherpa" and base._embed_log.name == "sherpa.embed" and doc_replace._log is base._log
    bound = [m for m in _MODULES if m not in ("base", "doc_replace")
             and {"_log", "_embed_log"} & set(vars(importlib.import_module(f"sherpa.es.{m}")))]
    assert bound == []


def test_install_refuses_a_name_bound_in_the_entrance_itself():
    import sys
    import types

    module = types.ModuleType("sherpa_entrance_probe")
    module.count = 1
    sys.modules[module.__name__] = module
    try:
        try:
            module_entrance.install(module.__name__, "sherpa.es", {"count": "indices"})
        except ImportError as e:
            assert "count" in str(e)
        else:
            raise AssertionError("入口に束縛された名前を受け入れた")
    finally:
        del sys.modules[module.__name__]
