"""部品 `sherpa.parts.read.kb_tools` の中の決まりと、置き場所への差し替えが読み手に届くことを確かめる。"""
from __future__ import annotations

import ast
import importlib
import inspect
import pathlib
import types
import typing

import pytest

from sherpa.parts.read import kb_tools
from sherpa import scope_sel

pytestmark = pytest.mark.unit

_DIR = pathlib.Path(kb_tools.__file__).resolve().parent
_MODULES = sorted(p.stem for p in _DIR.glob("*.py") if p.stem != "__init__")


def _part(name: str):
    return importlib.import_module(f"sherpa.parts.read.kb_tools.{name}")


def _tree(m: str) -> ast.Module:
    return ast.parse((_DIR / f"{m}.py").read_text(encoding="utf-8"))


def test_siblings_are_imported_as_modules_only():
    """部品の中のモジュールどうしは `from . import <モジュール>` で引く（値で import すると、差し替える場所が 2 つに分かれる）。
    部品の中から個人ファイルの道具（`..personal`）は引かない。"""
    for path in sorted(_DIR.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                assert node.module is None and all(a.name in _MODULES for a in node.names), f"{path.name}:{node.lineno}"
            if isinstance(node, ast.ImportFrom) and node.level == 2:
                assert node.module != "personal", f"{path.name}:{node.lineno}"
                assert node.module is not None or "personal" not in {a.name for a in node.names}, f"{path.name}:{node.lineno}"
            if isinstance(node, ast.ImportFrom) and not node.level:
                assert not (node.module or "").startswith("sherpa.parts.read"), f"{path.name}:{node.lineno}"


def _top_level_names(m: str) -> set[str]:
    """モジュールの最上位で束縛する名前（関数・クラス・代入と、部品の外から値で取り込んだ名前）。"""
    module = _part(m)
    out: set[str] = set()
    for node in _tree(m).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            out.update(n.id for target in targets for n in ast.walk(target) if isinstance(n, ast.Name))
        elif isinstance(node, ast.ImportFrom) and node.level >= 2:
            out.update(a.asname or a.name for a in node.names
                       if not isinstance(getattr(module, a.asname or a.name), types.ModuleType))
    return out


def test_top_level_names_have_exactly_one_home():
    """部品の最上位の名前は、モジュールごとに重ならず、ほかのモジュールにも束縛されない（差し替える場所を 1 つにする）。"""
    homes: dict[str, str] = {}
    for m in _MODULES:
        for name in _top_level_names(m):
            assert homes.setdefault(name, m) == m, f"{name} が {homes[name]} と {m} の両方にある"
    assert len(homes) == 218   # 定義 210・取り込んだ名前 8（うち再ランキングの rerank_hits が定義 11・取り込み 1）
    loaded = {m: _part(m) for m in _MODULES}
    for name, owner in homes.items():
        others = [m for m, module in loaded.items() if m != owner and name in vars(module)]
        assert not others, f"{name} が {owner} のほかに {others} にも束縛されている"


def test_owner_patch_reaches_readers_inside_the_part(monkeypatch):
    """置き場所の名前の差し替えが、部品の中でその名前を読む関数に届く（戻すと元の値に戻る）。"""
    doc_paths, base = _part("doc_paths"), _part("base")
    graph_cards = _part("graph_cards")
    original_verify, original_open, original_max = (
        doc_paths.verify_doc_exists, doc_paths._open_file_nofollow_walk, base.TOOL_RESULT_MAX_BYTES)

    def _fake_open(*a, **kw):
        raise AssertionError("patched")
    monkeypatch.setattr(doc_paths, "verify_doc_exists", lambda doc, world, sp=None: doc == "a.md")
    monkeypatch.setattr(doc_paths, "_open_file_nofollow_walk", _fake_open)
    monkeypatch.setattr(base, "TOOL_RESULT_MAX_BYTES", 123)
    card = {"evidence": {"grep": [{"doc_id": "a.md"}, {"doc_id": "b.md"}]}}
    assert graph_cards._card_verified_doc_ids(card, "w") == {"a.md"}
    with pytest.raises(AssertionError, match="patched"):
        doc_paths._open_file_nofollow_walk()
    assert base.TOOL_RESULT_MAX_BYTES == 123
    monkeypatch.undo()
    assert doc_paths.verify_doc_exists is original_verify
    assert doc_paths._open_file_nofollow_walk is original_open
    assert base.TOOL_RESULT_MAX_BYTES == original_max


def test_owner_patch_reaches_readers_outside_the_part(monkeypatch):
    """置き場所への差し替えが、部品の外の読み手（道具の振り分け・点数と順位の取り出し・行数の数え）に届く。"""
    import types

    from sherpa import tool_dispatch
    from sherpa.providers.codex import structured
    dispatch, hit_state, doc_paths = _part("dispatch"), _part("hit_state"), _part("doc_paths")

    monkeypatch.setattr(dispatch, "run_tool", lambda name, *a, **kw: ("dispatch", name))
    assert tool_dispatch.run_tool("read_doc", {}, "w", scope_sel.ALL) == ("dispatch", "read_doc")
    monkeypatch.setattr(hit_state, "pop_hit_scores", lambda: ["score"])
    monkeypatch.setattr(hit_state, "pop_hit_ranks", lambda: ["rank"])
    assert (tool_dispatch.pop_hit_scores(), tool_dispatch.pop_hit_ranks()) == (["score"], ["rank"])
    closed = []
    monkeypatch.setattr(doc_paths, "_open_doc_stream",
                        lambda world, doc_id, sp, layer: (types.SimpleNamespace(close=lambda: closed.append(doc_id)), None))
    monkeypatch.setattr(doc_paths, "_stream_doc_lines",
                        lambda f: (types.SimpleNamespace(truncated=False), iter(["a", "b", "c"]), None))
    assert structured._line_count("x.md", "w") == 3 and closed == ["x.md"]


def test_only_run_tool_is_wrapped_by_the_exclusion_filter():
    """除外の規則の包み（`path_rules.filtered_tool`）が付くのは `dispatch.run_tool` だけ（二重がけにしない）。"""
    wrapped = []
    for m in _MODULES:
        module = _part(m)
        for name, obj in vars(module).items():
            if inspect.isfunction(obj) and obj.__module__ == module.__name__ and hasattr(obj, "__wrapped__"):
                wrapped.append(f"{m}.{name}")
    assert sorted(wrapped) == ["dispatch.run_tool", "text_read._reading"]
    reader = _part("text_read")._reading
    assert inspect.isgeneratorfunction(reader.__wrapped__)
    assert reader.__code__.co_filename == importlib.import_module("contextlib").contextmanager.__code__.co_filename
    assert _part("dispatch").run_tool.__wrapped__.__module__ == "sherpa.parts.read.kb_tools.dispatch"


def test_type_hints_of_the_parts_resolve_at_runtime():
    """部品の関数の型注釈が、置き場所のモジュールで実行時に解決できる。"""
    checked = 0
    for m in _MODULES:
        module = _part(m)
        for name, obj in vars(module).items():
            if not inspect.isfunction(obj) or obj.__module__ != module.__name__:
                continue
            try:
                typing.get_type_hints(obj, include_extras=True)
            except Exception as e:
                pytest.fail(f"{m}.{name}: {e!r}")
            checked += 1
    assert checked == 129   # うち再ランキングの rerank_hits が 7
