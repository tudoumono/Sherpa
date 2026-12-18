"""部品 `sherpa.startup` の中の決まりと、入口 `sherpa.api` の転送を確かめる。"""
from __future__ import annotations

import ast
import importlib
import inspect
import pathlib
import re
import typing

import pytest

from sherpa import api, module_entrance

pytestmark = pytest.mark.unit

_ROOT = pathlib.Path(api.__file__).resolve().parents[1]
_DIR = _ROOT / "sherpa" / "startup"
_MODULES = sorted(p.stem for p in _DIR.glob("*.py") if p.stem != "__init__")


def _part(name: str):
    return importlib.import_module(f"sherpa.startup.{name}")


def _tree(m: str) -> ast.Module:
    return ast.parse((_DIR / f"{m}.py").read_text(encoding="utf-8"))


def test_siblings_are_imported_as_modules_only():
    """部品の中のモジュールどうしは `from . import <モジュール>` で引く。部品の中から入口（`sherpa.api`）は引かない。"""
    for m in _MODULES:
        for node in ast.walk(_tree(m)):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                assert node.module is None and all(a.name in _MODULES for a in node.names), f"{m}:{node.lineno}"
            if isinstance(node, ast.ImportFrom) and not node.level:
                assert node.module != "sherpa.api" and not (node.module or "").startswith("sherpa.startup"), \
                    f"{m}:{node.lineno}"
                assert not (node.module == "sherpa" and any(a.name == "api" for a in node.names)), f"{m}:{node.lineno}"


def test_entrance_names_have_exactly_one_home():
    """入口の表は部品の最上位の名前（と common が束ねる外の名前）とちょうど一致し、名前ごとの束縛は置き場所の 1 つだけ。"""
    owners = module_entrance.owners_of(api)
    assert len(owners) == 58   # 定義 57・common が束ねる外の名前 1（`_USERS_DIR`）
    assert next(iter(owners.values())) == "common"
    for m in _MODULES:
        defined: set[str] = set()
        for node in _tree(m).body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                defined.add(node.name)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                defined.update(t.id for t in targets if isinstance(t, ast.Name))
            elif isinstance(node, ast.ImportFrom) and not node.level:
                defined.update(a.asname or a.name for a in node.names if owners.get(a.asname or a.name) == m)
        assert defined == {n for n, o in owners.items() if o == m}, m
    loaded = {m: _part(m) for m in _MODULES}
    for name, owner in owners.items():
        assert name not in vars(api), f"{name} が入口にも束縛されている"
        others = [m for m, module in loaded.items() if m != owner and name in vars(module)]
        assert not others, f"{name} が {owner} のほかに {others} にも束縛されている"
        assert getattr(api, name) is getattr(loaded[owner], name), name


def test_entrance_patches_reach_the_readers_inside(monkeypatch, tmp_path):
    """入口の名前の差し替え（`_USERS_DIR` と掃除の関数）が、部品の中でその名前を読む関数に届く（戻すと元の値に戻る）。"""
    common = _part("common")
    original_dir, original_sweep = common._USERS_DIR, _part("maintenance")._sweep_expired_workspace
    monkeypatch.setattr(api, "_USERS_DIR", tmp_path / "no-such-users")
    assert api._gc_orphan_workspace_files() == {"skipped": "no_users_dir"}
    (tmp_path / "users").mkdir()
    monkeypatch.setattr(api, "_USERS_DIR", tmp_path / "users")
    assert api._gc_orphan_workspace_files() == {"deleted": 0, "failed": 0}
    called: list[str] = []
    monkeypatch.setattr(api, "_sweep_expired_workspace", lambda: called.append("ws"))
    monkeypatch.setattr(api, "_gc_orphan_workspace_files", lambda: called.append("gc"))
    monkeypatch.setattr(api, "_sweep_expired_announcements", lambda: called.append("ann"))
    monkeypatch.setattr(api, "_sweep_expired_codex_sessions", lambda: called.append("codex"))
    api._run_workspace_maintenance()
    assert called == ["ws", "gc", "ann", "codex"]
    monkeypatch.undo()
    assert common._USERS_DIR is original_dir
    assert _part("maintenance")._sweep_expired_workspace is original_sweep


def test_globals_written_by_a_function_live_in_its_module():
    """`global` で書き換える名前は、書き換える関数と同じモジュールに置く。"""
    found = []
    owners = module_entrance.owners_of(api)
    for m in _MODULES:
        for node in ast.walk(_tree(m)):
            if isinstance(node, ast.Global):
                for name in node.names:
                    found.append(name)
                    assert owners.get(name) == m, f"{m}: global {name}"
    assert sorted(found) == ["_auth_startup_audited", "_last_embed_switch_hold", "_last_key_seed_hold"]


def test_names_called_through_the_entrance_are_reachable():
    """`sherpa.lifespan` と健康確認（`sherpa.routers.system`）が置き場所のモジュールから呼ぶ名前が、置き場所にも入口にもある。"""
    called = set()
    pattern = r"\b(" + "|".join(_MODULES) + r")\.(_?[A-Za-z][A-Za-z0-9_]*)\("
    for rel in ("sherpa/lifespan.py", "sherpa/routers/system.py"):
        called |= set(re.findall(pattern, (_ROOT / rel).read_text(encoding="utf-8")))
    assert len(called) >= 20
    owners = module_entrance.owners_of(api)
    for m, name in sorted(called):
        assert callable(getattr(_part(m), name)), f"{m}.{name}"
        assert owners.get(name) == m, f"{m}.{name}"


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
    assert checked == 36
