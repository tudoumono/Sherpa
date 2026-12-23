"""部品 `sherpa.routers.extras` の中の決まりと、置き場所への差し替えが読み手に届くことを確かめる。"""
from __future__ import annotations

import ast
import importlib
import inspect
import json
import pathlib
import typing

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel

from _fresh_import import run_script

from sherpa.routers import extras

pytestmark = pytest.mark.unit

_DIR = pathlib.Path(extras.__file__).resolve().parent
_MODULES = sorted(p.stem for p in _DIR.glob("*.py") if p.stem != "__init__")
# 分ける前の `extras_router` のルートの並び（登録順）。
_ROUTES = [
    ("GET", "/update-wait"),
    ("GET", "/health/summary"), ("GET", "/admin/health"), ("GET", "/notifications"), ("GET", "/admin/log-status"),
    ("GET", "/announcements"), ("POST", "/admin/announcements"), ("PATCH", "/admin/announcements/{id}"),
    ("DELETE", "/admin/announcements/{id}"),
    ("GET", "/admin/settings"), ("PUT", "/admin/settings"),
    ("POST", "/admin/settings/openai-endpoint-test"), ("POST", "/admin/settings/ollama-test"),
    ("POST", "/ext/v1/admin/keys"), ("GET", "/ext/v1/admin/keys"), ("DELETE", "/ext/v1/admin/keys/{key_id}"),
    ("POST", "/ext/v1/admin/keys/recover"),
    ("POST", "/ext/v1/keys"), ("GET", "/ext/v1/keys"), ("DELETE", "/ext/v1/keys/{key_id}"), ("POST", "/ext/v1/keys/recover"),
    ("POST", "/ext/v1/admin/keys/impact"),
    ("POST", "/ext/v1/admin/keys/{key_id}/rotate"),
    ("POST", "/ext/v1/keys/{key_id}/rotate"),
    ("POST", "/ext/v1/admin/keys/{key_id}/migrate"),
    ("GET", "/admin/ai"), ("POST", "/admin/ai/connections/remove"), ("PUT", "/admin/ai"),
    ("POST", "/admin/ai/use"), ("POST", "/admin/ai/models"),
]
_UUID = "123e4567-e89b-12d3-a456-426614174000"
_BODIES = {("PUT", "/admin/ai"): {"revision": "x", "connections": {}},
           ("POST", "/admin/ai/connections/remove"): {"revision":"x", "connection":"cloud", "approved":False},
           ("POST", "/admin/ai/use"): {"revision":"x", "connection":"cloud", "model":"example", "purpose":"check"},
           ("POST", "/admin/ai/models"): {"revision":"x", "connection":"cloud", "approved":False},
           ("POST", "/admin/announcements"): {"title": "t", "body": "b"}, ("PATCH", "/admin/announcements/{id}"): {},
           ("PUT", "/admin/settings"): {}, ("POST", "/admin/settings/openai-endpoint-test"): {},
           ("POST", "/admin/settings/ollama-test"): {}, ("POST", "/ext/v1/admin/keys"): {"permissions": ["search"], "label": "x"},
           ("POST", "/ext/v1/admin/keys/recover"): {"client_op_id": _UUID}, ("POST", "/ext/v1/keys"): {"permissions": ["search"], "label": "x"},
           ("POST", "/ext/v1/admin/keys/impact"): {"user_api_keys_allowed": False, "user_api_keys_permissions": []},
    ("POST", "/ext/v1/admin/keys/{key_id}/rotate"): {"revision": 0, "client_op_id": "00000000-0000-4000-8000-000000000000"},
    ("POST", "/ext/v1/admin/keys/{key_id}/migrate"): {"revision": 0, "permissions": ["search"]},
    ("POST", "/ext/v1/keys/{key_id}/rotate"): {"revision": 0, "client_op_id": "00000000-0000-4000-8000-000000000000"},
    ("POST", "/ext/v1/keys/recover"): {"client_op_id": _UUID}}


def _part(name: str):
    return importlib.import_module(f"sherpa.routers.extras.{name}")


def _tree(m: str) -> ast.Module:
    return ast.parse((_DIR / f"{m}.py").read_text(encoding="utf-8"))


def _route_list(routes) -> list[tuple[str, str]]:
    return [(m, r.path) for r in routes for m in sorted(r.methods)]


def _request_models() -> list[type[BaseModel]]:
    return [obj for m in _MODULES for obj in vars(_part(m)).values()
            if isinstance(obj, type) and issubclass(obj, BaseModel) and obj.__module__ == _part(m).__name__]


def test_siblings_are_imported_as_modules_only():
    """部品の中のモジュールどうしは `from . import <モジュール>` で引く（値で import すると、差し替える場所が 2 つに分かれる）。"""
    for path in sorted(_DIR.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                assert node.module is None and all(a.name in _MODULES for a in node.names), f"{path.name}:{node.lineno}"
            if isinstance(node, ast.ImportFrom) and not node.level:
                assert not (node.module or "").startswith("sherpa.routers.extras"), f"{path.name}:{node.lineno}"


def test_top_level_names_have_exactly_one_home():
    """部品の最上位で定義した名前（関数・クラス・代入）は、モジュールごとに重ならず、ほかのモジュールにも束縛されない。"""
    homes: dict[str, str] = {}
    for m in _MODULES:
        for node in _tree(m).body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                names = [node.name]
            elif isinstance(node, ast.Assign):
                names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            else:
                continue
            for name in names:
                assert homes.setdefault(name, m) == m, f"{name} が {homes[name]} と {m} の両方で定義されている"
    assert len(homes) == 171
    loaded = {m: _part(m) for m in _MODULES}
    for name, owner in homes.items():
        others = [m for m, module in loaded.items() if m != owner and name in vars(module)]
        assert not others, f"{name} が {owner} のほかに {others} にも束縛されている"


def test_only_base_imports_the_login_checks():
    """ログインと管理者の判定（`sherpa.deps`）を引くのは `base` だけ。どの部品も `sherpa.api` を引かない。"""
    for m in _MODULES:
        for node in ast.walk(_tree(m)):
            if isinstance(node, ast.ImportFrom) and not node.level:
                assert node.module != "sherpa.deps" or m == "base", m
                assert node.module != "sherpa.api" and not (node.module == "sherpa" and any(
                    a.name == "api" for a in node.names)), m
            if isinstance(node, ast.Import):
                assert not any(a.name == "sherpa.api" for a in node.names), m


def test_base_patch_of_current_user_reaches_every_route(monkeypatch):
    """`base` の `_current_user` の差し替えが、どの部品のルートにも届く（戻すと元の関数に戻る）。"""
    base = _part("base")
    original = base._current_user

    def _teapot(request, **kw):
        raise HTTPException(418, "patched")
    monkeypatch.setattr(base, "_current_user", _teapot)
    app = FastAPI()
    app.include_router(base.extras_router)
    client = TestClient(app)
    for method, path in _ROUTES:
        url = path.replace("{id}", "1").replace("{key_id}", "1")
        body = _BODIES.get((method, path))
        r = client.request(method, url, **({"json": body} if body is not None else {}))
        assert r.status_code == 418, (method, path, r.status_code, r.text)
    monkeypatch.undo()
    assert base._current_user is original


@pytest.mark.slow
def test_routes_keep_their_order_after_a_fresh_import_of_the_app():
    """新しいプロセスで `sherpa.api` を読み込んだとき、`extras_router` のルートの並びが分ける前と同じ。"""
    out = run_script(
        "import json\n"
        "import sherpa.api\n"
        "from sherpa.routers.extras import base\n"
        "print(json.dumps([[m, r.path] for r in base.extras_router.routes for m in sorted(r.methods)]))\n")
    assert [tuple(x) for x in json.loads(out.splitlines()[-1])] == _ROUTES
    assert _route_list(_part("base").extras_router.routes) == _ROUTES


def test_type_hints_of_the_parts_resolve_at_runtime():
    """部品の関数・クラス（メソッドを含む）の型注釈が、置き場所のモジュールで実行時に解決でき、要求のモデルの組み立てが済んでいる。"""
    checked = 0
    for m in _MODULES:
        module = _part(m)
        for name, obj in vars(module).items():
            if getattr(obj, "__module__", None) != module.__name__:
                continue
            targets = [(name, obj)] if inspect.isfunction(obj) or inspect.isclass(obj) else []
            if inspect.isclass(obj):
                targets += [(f"{name}.{k}", v) for k, v in vars(obj).items() if inspect.isfunction(v)]
            for label, target in targets:
                try:
                    typing.get_type_hints(target, include_extras=True)
                except Exception as e:
                    pytest.fail(f"{m}.{label}: {e!r}")
                checked += 1
    assert checked == 150
    models = _request_models()
    assert len(models) == 18
    assert all(cls.__pydantic_complete__ for cls in models)


def test_module_names_differ_from_every_field_name():
    """部品のモジュールの名前は、どの要求のモデルの欄の名前・別名とも重ならない（型注釈の `モジュール.名前` が欄の既定値に化けるのを防ぐ）。"""
    modules = set(_MODULES)
    for cls in _request_models():
        for name, field in cls.model_fields.items():
            assert name not in modules and field.alias not in modules, f"{cls.__name__}.{name}"


def test_owner_patch_reaches_readers_outside_the_part(monkeypatch):
    """置き場所（`settings_check`・`settings_view`）への差し替えが、部品の外の読み手（埋め込みの設定の検証・起動時の掃除）に届く。"""
    from sherpa import store
    from sherpa.routers import embed_tuning
    from sherpa.startup import maintenance

    monkeypatch.setattr(_part("settings_check"), "_validate_central_ollama_url", lambda value, field: f"checked:{value}")
    assert embed_tuning.validated_updates({"ollama_embed_url": "x"}) == {"ollama_embed_url": "checked:x"}
    monkeypatch.setattr(store, "get_system_settings", lambda: {})
    monkeypatch.setattr(_part("settings_view"), "effective_codex_session_retention_days", lambda settings: 0)
    assert maintenance._sweep_expired_codex_sessions() == {"skipped": "unlimited"}


def test_owner_patch_of_current_user_reaches_the_app_routes(monkeypatch):
    """`base` の `_current_user` の差し替えが、アプリ（`sherpa.api.app`）に付いたどのルートにも届く。"""
    from sherpa import api

    def _teapot(request, **kw):
        raise HTTPException(418, "patched")
    monkeypatch.setattr(_part("base"), "_current_user", _teapot)
    client = TestClient(api.app)
    for method, path in _ROUTES:
        url = path.replace("{id}", "1").replace("{key_id}", "1")
        body = _BODIES.get((method, path))
        r = client.request(method, url, **({"json": body} if body is not None else {}))
        assert r.status_code == 418, (method, path, r.status_code, r.text)
