"""`sherpa.api` の属性名と種類・`app` の形（ルートの並び・ミドルウェアの並び・OpenAPI）を期待値（goldens/api_surface.txt）に固定する。

起動時の処理を部品へ分けた後も、入口から同じ名前が同じ種類で読め、ルートの登録順・ミドルウェアの順・OpenAPI が変わらないことを確かめる。dunder は除く。

期待値の作り直し（意図した増減のときだけ。差分を見てからコミットする）:

    PYTHONPATH=. .venv/bin/python -c \
        "import sys; sys.path.insert(0, 'tests/unit'); \
         import test_api_surface as t; t._write_golden()"
"""
from __future__ import annotations

import hashlib
import inspect
import json
import pathlib

import pytest

pytestmark = pytest.mark.unit

from sherpa import api

_GOLDEN = pathlib.Path(__file__).resolve().parent / "goldens" / "api_surface.txt"


def _kind(value) -> str:
    if inspect.ismodule(value):
        return "module"
    if inspect.isclass(value):
        return "class"
    if callable(value):
        return "function"
    return "constant"


def _routes() -> list[str]:
    out = []
    for r in api.app.routes:
        methods = ",".join(sorted(getattr(r, "methods", None) or ()))
        dependant = getattr(r, "dependant", None)
        deps = len(dependant.dependencies) if dependant is not None else "-"
        out.append(f"route {type(r).__name__} {getattr(r, 'path', '')} [{methods}] {getattr(r, 'name', '')} deps={deps}")
    return out


def _surface() -> list[str]:
    names = sorted(f"name {name} {_kind(getattr(api, name))}" for name in dir(api) if not name.startswith("__"))
    middleware = [f"middleware {m.cls.__name__}" for m in api.app.user_middleware]
    schema = json.dumps(api.app.openapi(), ensure_ascii=False)
    return names + _routes() + middleware + [f"openapi sha256={hashlib.sha256(schema.encode('utf-8')).hexdigest()}"]


def _write_golden() -> None:
    _GOLDEN.write_text("\n".join(_surface()) + "\n", encoding="utf-8")


def test_api_surface_matches_golden():
    expected = _GOLDEN.read_text(encoding="utf-8").splitlines()
    actual = _surface()
    assert actual == expected, (
        "sherpa.api の名前の一覧・app の形が期待値と違う。\n"
        f"増えた: {sorted(set(actual) - set(expected))}\n"
        f"消えた・変わった: {sorted(set(expected) - set(actual))}"
    )
