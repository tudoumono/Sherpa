"""部品 `sherpa.routers.world_admin` の中の決まりと、置き場所への差し替えが読み手に届くことを確かめる。"""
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

from sherpa.routers import world_admin

pytestmark = pytest.mark.unit

_DIR = pathlib.Path(world_admin.__file__).resolve().parent
_MODULES = sorted(p.stem for p in _DIR.glob("*.py") if p.stem != "__init__")
_ROUTERS = ("ingest_preview_router", "worlds_router", "ingest_runs_router")
# 分ける前の 3 つのルーターのルートの並び（登録順）。
_ROUTES = {
    "ingest_preview_router": [("GET", "/ingest/preview"), ("GET", "/ingest/preview/graph")],
    "worlds_router": [
        ("GET", "/world-options"), ("GET", "/fs/list"), ("GET", "/worlds"), ("GET", "/worlds/{wid}/status"),
        ("POST", "/worlds/{wid}/recount"), ("POST", "/worlds"), ("POST", "/worlds/diff"), ("POST", "/worlds/disk-estimate"),
        ("POST", "/worlds/{wid}/file-state"), ("GET", "/worlds/{wid}/resolve-settings"),
        ("PUT", "/worlds/{wid}/resolve-settings"), ("POST", "/worlds/{wid}/rebind"), ("POST", "/worlds/{wid}/refresh"),
        ("POST", "/worlds/{wid}/rag_regenerate_rules"), ("POST", "/worlds/{wid}/reconvert"), ("DELETE", "/worlds/{wid}"),
        ("GET", "/worlds/{wid}/graph-rebuild"), ("POST", "/worlds/{wid}/graph-rebuild"),
        ("GET", "/worlds/{wid}/source-recheck"), ("POST", "/worlds/{wid}/source-recheck"),
    ],
    "ingest_runs_router": [("POST", "/ingest/rerun"), ("GET", "/ingest/workers"), ("GET", "/ingest/runs")],
}
_BODIES = {("POST", "/worlds/{wid}/source-recheck"): {"token": "test"},
           ("POST", "/worlds"): {"path": "/x"}, ("POST", "/worlds/diff"): {"path": "/x"},
           ("POST", "/worlds/disk-estimate"): {}, ("PUT", "/worlds/{wid}/resolve-settings"): {},
           ("POST", "/worlds/{wid}/rebind"): {"path": "/x"}, ("POST", "/worlds/{wid}/reconvert"): {"rel": "a"},
           ("POST", "/ingest/rerun"): {}}
# base だけが引く外の名前（ログインと管理者の判定・資料フォルダの名前の解決と検証・プレビューの組み立て）。
_BASE_ONLY_IMPORTS = {"sherpa.deps", "sherpa.grep_tool", "sherpa.preview_service"}


def _part(name: str):
    return importlib.import_module(f"sherpa.routers.world_admin.{name}")


def _tree(m: str) -> ast.Module:
    return ast.parse((_DIR / f"{m}.py").read_text(encoding="utf-8"))


def _route_list(routes) -> list[tuple[str, str]]:
    return [(m, r.path) for r in routes for m in sorted(r.methods)]


def _request_models() -> list[type[BaseModel]]:
    return [obj for m in _MODULES for obj in vars(_part(m)).values()
            if isinstance(obj, type) and issubclass(obj, BaseModel) and obj.__module__ == _part(m).__name__]


def _app() -> TestClient:
    app = FastAPI()
    for label in _ROUTERS:
        app.include_router(getattr(_part("base"), label))
    return TestClient(app)


def test_siblings_are_imported_as_modules_only():
    """部品の中のモジュールどうしは `from . import <モジュール>` で引く（値で import すると、差し替える場所が 2 つに分かれる）。"""
    for path in sorted(_DIR.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                assert node.module is None and all(a.name in _MODULES for a in node.names), f"{path.name}:{node.lineno}"
            if isinstance(node, ast.ImportFrom) and not node.level:
                assert not (node.module or "").startswith("sherpa.routers.world"), f"{path.name}:{node.lineno}"


def test_top_level_names_have_exactly_one_home():
    """部品の最上位で定義した名前（関数・クラス・代入）は、モジュールごとに重ならず、ほかのモジュールにも束縛されない。"""
    homes: dict[str, str] = {}
    for m in _MODULES:
        for node in _tree(m).body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                names = [node.name]
            elif isinstance(node, ast.Assign):
                names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            elif isinstance(node, ast.AnnAssign):
                names = [node.target.id]
            else:
                continue
            for name in names:
                assert homes.setdefault(name, m) == m, f"{name} が {homes[name]} と {m} の両方で定義されている"
    assert len(homes) == 68
    loaded = {m: _part(m) for m in _MODULES}
    for name, owner in homes.items():
        others = [m for m, module in loaded.items() if m != owner and name in vars(module)]
        assert not others, f"{name} が {owner} のほかに {others} にも束縛されている"


def test_only_base_imports_the_outside_names_tests_patch():
    """試験が差し替える外の名前（`sherpa.deps`・`valid_world`・プレビューの組み立て）を引くのは `base` だけ。どの部品も `sherpa.api` を引かない。"""
    for m in _MODULES:
        for node in ast.walk(_tree(m)):
            if isinstance(node, ast.ImportFrom) and not node.level:
                assert node.module not in _BASE_ONLY_IMPORTS or m == "base", (m, node.module)
                assert node.module != "sherpa.api" and not (node.module == "sherpa" and any(
                    a.name == "api" for a in node.names)), m
            if isinstance(node, ast.Import):
                assert not any(a.name == "sherpa.api" for a in node.names), m


def test_each_router_lives_in_base_once():
    """3 つのルーターは `base` に 1 つずつだけ置く。"""
    for label in _ROUTERS:
        homes = [m for m in _MODULES if label in vars(_part(m))]
        assert homes == ["base"], (label, homes)


def test_routes_keep_their_order():
    """3 つのルーターのルートの並びが、分ける前と同じ。"""
    for label in _ROUTERS:
        assert _route_list(getattr(_part("base"), label).routes) == _ROUTES[label], label


def test_base_patch_of_current_user_reaches_every_route(monkeypatch):
    """`base` の `_current_user` の差し替えが、どの部品のルートにも届く（戻すと元の関数に戻る）。"""
    base = _part("base")
    original = base._current_user

    def _teapot(request, **kw):
        raise HTTPException(418, "patched")
    monkeypatch.setattr(base, "_current_user", _teapot)
    client = _app()
    for label in _ROUTERS:
        for method, path in _ROUTES[label]:
            url = path.replace("{wid}", "w1")
            body = _BODIES.get((method, path))
            r = client.request(method, url, **({"json": body} if body is not None else {}))
            assert r.status_code == 418, (method, path, r.status_code, r.text)
    monkeypatch.undo()
    assert base._current_user is original


def test_owner_patch_of_dispatch_reaches_the_routes_that_accept(monkeypatch):
    """`dispatch` の `_dispatch`（と `base` の判定の `valid_world`）の差し替えが、受付をする部品のルートに届く。"""
    base, dispatch = _part("base"), _part("dispatch")
    calls = []

    def _fake(wid, op, fingerprint, payload=None, **kw):
        calls.append(op)
        raise HTTPException(418, "patched")
    monkeypatch.setattr(base, "_current_user", lambda request, **kw: {"uid": "u", "role": "admin"})
    monkeypatch.setattr(dispatch, "_dispatch", _fake)
    monkeypatch.setattr(base, "valid_world", lambda w: True)
    r = _app().post("/ingest/rerun", json={"world": "w1"})
    assert (r.status_code, calls) == (418, ["rerun"])


def test_owner_writes_to_the_run_state_reach_the_readers(monkeypatch):
    """`run_summary` の作り置きの読み書き（期限・`_run_state`・作り置きの表の消去）が、作り置きの読み手に届く。"""
    summary = _part("run_summary")
    monkeypatch.setattr(summary, "_RUN_STATE_TTL_SEC", 60.0)
    monkeypatch.setattr(summary, "_run_state", lambda wid: {"wid": wid})
    summary._run_state_cache.clear()
    assert summary._run_state_cached("wb") == {"wid": "wb"} and "wb" in summary._run_state_cache
    monkeypatch.setattr(summary, "_run_state", lambda wid: {"wid": "changed"})
    assert summary._run_state_cached("wb") == {"wid": "wb"}
    summary._run_state_forget("wb")
    assert summary._run_state_cached("wb") == {"wid": "changed"}
    summary._run_state_cache.clear()
    assert summary._run_state_cache == {}


@pytest.mark.slow
def test_routes_keep_their_order_after_a_fresh_import_of_the_app():
    """新しいプロセスで `sherpa.api` を読み込んだとき、3 つのルーターのルートの並びが分ける前と同じ。"""
    out = run_script(
        "import json\n"
        "import sherpa.api\n"
        "from sherpa.routers.world_admin import base\n"
        "print(json.dumps({k: [[m, r.path] for r in getattr(base, k).routes for m in sorted(r.methods)]\n"
        "                  for k in ('ingest_preview_router', 'worlds_router', 'ingest_runs_router')}))\n")
    got = json.loads(out.splitlines()[-1])
    assert {k: [tuple(x) for x in v] for k, v in got.items()} == _ROUTES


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
    assert checked == 50   # 関数 43・クラス 7
    models = _request_models()
    assert len(models) == 7
    assert all(cls.__pydantic_complete__ for cls in models)


def test_module_names_differ_from_every_field_name():
    """部品のモジュールの名前は、どの要求のモデルの欄の名前・別名とも重ならない（型注釈の `モジュール.名前` が欄の既定値に化けるのを防ぐ）。"""
    modules = set(_MODULES)
    for cls in _request_models():
        for name, field in cls.model_fields.items():
            assert name not in modules and field.alias not in modules, f"{cls.__name__}.{name}"


def test_owner_patch_of_current_user_reaches_the_app_routes(monkeypatch):
    """`base` の `_current_user` の差し替えが、アプリ（`sherpa.api.app`）に付いたどのルートにも届く。"""
    from sherpa import api

    def _teapot(request, **kw):
        raise HTTPException(418, "patched")
    monkeypatch.setattr(_part("base"), "_current_user", _teapot)
    client = TestClient(api.app)
    for label in _ROUTERS:
        for method, path in _ROUTES[label]:
            url = path.replace("{wid}", "w1")
            body = _BODIES.get((method, path))
            r = client.request(method, url, **({"json": body} if body is not None else {}))
            assert r.status_code == 418, (method, path, r.status_code, r.text)


def test_owner_patch_of_the_run_state_ttl_reaches_the_reader(monkeypatch):
    """`run_summary` の作り置きの期限と `_run_state` の差し替えが、部品の中の読み手（`_run_state_cached`）に届く（試験全体の自動の差し替えの付け替え先）。"""
    summary = _part("run_summary")
    answers = iter([{"n": 1}, {"n": 2}])
    monkeypatch.setattr(summary, "_run_state", lambda wid: next(answers))
    monkeypatch.setattr(summary, "_RUN_STATE_TTL_SEC", 0.0)
    summary._run_state_cache.clear()
    assert summary._run_state_cached("wt") == {"n": 1}
    assert summary._run_state_cached("wt") == {"n": 2}
    summary._run_state_cache.clear()
