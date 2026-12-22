"""部品 `sherpa.api_models` の中の決まりと、置き場所への差し替えが読み手に届くことを確かめる。"""
from __future__ import annotations

import ast
import importlib
import pathlib
import typing

import pytest
from pydantic import BaseModel

from sherpa import api_models

pytestmark = pytest.mark.unit

_DIR = pathlib.Path(api_models.__file__).resolve().parent
_MODULES = sorted(p.stem for p in _DIR.glob("*.py") if p.stem != "__init__")


def _loaded() -> dict:
    return {m: importlib.import_module(f"sherpa.api_models.{m}") for m in _MODULES}


def _models() -> list[type[BaseModel]]:
    return [obj for module in _loaded().values() for obj in vars(module).values()
            if isinstance(obj, type) and issubclass(obj, BaseModel) and obj.__module__ == module.__name__]


def _top_level_names(path: pathlib.Path) -> set[str]:
    out: set[str] = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.ClassDef):
            out.add(node.name)
        elif isinstance(node, ast.Assign):
            out.update(t.id for t in node.targets if isinstance(t, ast.Name))
    return out


def test_siblings_are_imported_as_modules_only():
    """部品の中のモジュールどうしは `from . import <モジュール>` で引く（値で import すると、差し替える場所が 2 つに分かれる）。"""
    for path in sorted(_DIR.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                assert node.module is None and all(a.name in _MODULES for a in node.names), f"{path.name}:{node.lineno}"


def test_top_level_names_have_exactly_one_home():
    """部品の最上位の名前（クラス・代入）は、モジュールごとに重ならず、ほかのモジュールにも束縛されない。"""
    homes: dict[str, str] = {}
    for m in _MODULES:
        for name in _top_level_names(_DIR / f"{m}.py"):
            assert homes.setdefault(name, m) == m, f"{name} が {homes[name]} と {m} の両方にある"
    assert len(homes) == 146
    loaded = _loaded()
    for name, owner in homes.items():
        others = [m for m, module in loaded.items() if m != owner and name in vars(module)]
        assert not others, f"{name} が {owner} のほかに {others} にも束縛されている"


def test_wire_datetime_is_one_object_everywhere():
    """日時の型 `WireDateTime` は `base` の 1 つだけで、ほかのモジュールは `base` を通して同じ物を使う。"""
    loaded = _loaded()
    for m, module in loaded.items():
        if m != "base":
            assert "WireDateTime" not in vars(module), m
            if "base" in vars(module):
                assert module.base.WireDateTime is loaded["base"].WireDateTime, m


def test_type_hints_of_every_model_resolve():
    """全部のモデルの型注釈が、置き場所のモジュールで実行時に解決でき、モデルの組み立てが済んでいる。"""
    models = _models()
    assert len(models) == 145
    for cls in models:
        try:
            typing.get_type_hints(cls, include_extras=True)
        except Exception as e:
            pytest.fail(f"{cls.__module__}.{cls.__name__}: {e!r}")
        assert cls.__pydantic_complete__, f"{cls.__module__}.{cls.__name__}"


def test_module_names_differ_from_every_field_name():
    """部品のモジュールの名前は、どのモデルの欄の名前・別名とも重ならない（型注釈の `モジュール.名前` が欄の既定値に化けるのを防ぐ）。"""
    modules = set(_MODULES)
    for cls in _models():
        for name, field in cls.model_fields.items():
            assert name not in modules and field.alias not in modules, f"{cls.__name__}.{name}"


def test_owner_patch_reaches_the_reader_in_the_part(monkeypatch):
    """`usage` の `UsageToolCalls` の差し替えが、同じモジュールの既定値の作り方（`AdminUsageStatsResponse.tool_calls`）に届き、戻すと元に戻る。"""
    from sherpa.api_models import usage

    field = usage.AdminUsageStatsResponse.model_fields["tool_calls"]
    original = usage.UsageToolCalls
    sentinel = object()
    monkeypatch.setattr(usage, "UsageToolCalls", lambda **kwargs: sentinel)
    assert field.get_default(call_default_factory=True) is sentinel
    monkeypatch.undo()
    assert usage.UsageToolCalls is original
    assert isinstance(field.get_default(call_default_factory=True), usage.UsageToolCalls)


def test_app_response_models_are_the_classes_of_the_part():
    """アプリ（`sherpa.api.app`）のルートの応答の型のうち部品のものは、どれも置き場所のモジュールのクラスそのもの。"""
    import sys

    from fastapi.routing import APIRoute

    from sherpa import api

    def _routes(routes):
        for r in routes:
            inner = getattr(r, "original_router", None)
            yield from _routes(inner.routes) if inner is not None else [r]
    seen = 0
    for route in _routes(api.app.routes):
        model = getattr(route, "response_model", None) if isinstance(route, APIRoute) else None
        if isinstance(model, type) and model.__module__.startswith("sherpa.api_models."):
            assert getattr(sys.modules[model.__module__], model.__name__) is model, (route.path, model)
            seen += 1
    assert seen == 52
