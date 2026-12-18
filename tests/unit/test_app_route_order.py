"""アプリ（`sherpa.api.app`）のルート表の並びを期待値（goldens/app_routes.txt）に固定する。

ルートの登録順は、ルートを持つモジュールを import した順で決まる。試験の読み込みの順に左右されないよう、新しいプロセスでも確かめる。

期待値の作り直し（意図した増減のときだけ。差分を見てからコミットする）:

    SHERPA_USE_FIXTURES=1 PYTHONPATH=. .venv/bin/python -c \
        "import sys; sys.path.insert(0, 'tests/unit'); \
         import test_app_route_order as t; t._write_golden()"

前段のヘッダーの形（`SHERPA_AUTH_MODE=front_header`）の期待値は goldens/app_routes_front_header.txt。作り直しは `t._write_golden_front_header()`。
"""
from __future__ import annotations

import json
import pathlib

import pytest

from _fresh_import import run_script

pytestmark = pytest.mark.unit

_GOLDEN = pathlib.Path(__file__).resolve().parent / "goldens" / "app_routes.txt"
_GOLDEN_FRONT_HEADER = _GOLDEN.with_name("app_routes_front_header.txt")
_FRONT_HEADER_ENV = {"SHERPA_USE_FIXTURES": "1", "SHERPA_AUTH_MODE": "front_header", "SHERPA_AUTH_DISABLED": None}

_DUMP = (
    "def _lines(routes):\n"
    "    out = []\n"
    "    for r in routes:\n"
    "        inner = getattr(r, 'original_router', None)\n"
    "        if inner is not None:\n"
    "            out += _lines(inner.routes)\n"
    "            continue\n"
    "        methods = ','.join(sorted(getattr(r, 'methods', None) or ()))\n"
    "        out.append(f\"{type(r).__name__} [{methods}] {getattr(r, 'path', '')} {getattr(r, 'name', '')}\")\n"
    "    return out\n"
)


def _table(app) -> list[str]:
    scope: dict = {}
    exec(_DUMP, scope)
    return scope["_lines"](app.routes) + [f"openapi {path}" for path in app.openapi()["paths"]]


def _write_golden() -> None:
    from sherpa import api
    _GOLDEN.write_text("\n".join(_table(api.app)) + "\n", encoding="utf-8")


def _fresh_table(first_imports: tuple[str, ...] = (), env: dict | None = None) -> list[str]:
    out = run_script(
        "import json\n"
        + "".join(f"import {m}\n" for m in first_imports)
        + "import sherpa.api\n"
        + _DUMP
        + "print(json.dumps(_lines(sherpa.api.app.routes)"
          " + ['openapi ' + p for p in sherpa.api.app.openapi()['paths']], ensure_ascii=False))\n",
        env=env or {"SHERPA_USE_FIXTURES": "1"}, timeout=120.0)
    return json.loads(out.splitlines()[-1])


def _write_golden_front_header() -> None:
    _GOLDEN_FRONT_HEADER.write_text("\n".join(_fresh_table(env=_FRONT_HEADER_ENV)) + "\n", encoding="utf-8")


def test_app_routes_keep_their_order():
    """アプリのルート表と OpenAPI のパスの並びが期待値と同じ。"""
    from sherpa import api
    assert _table(api.app) == _GOLDEN.read_text(encoding="utf-8").splitlines()


@pytest.mark.slow
def test_app_routes_keep_their_order_after_a_fresh_import():
    """新しいプロセスで `sherpa.api` を読み込んだときも、ルート表と OpenAPI のパスの並びが期待値と同じ。"""
    assert _fresh_table() == _GOLDEN.read_text(encoding="utf-8").splitlines()


@pytest.mark.slow
def test_app_routes_keep_their_order_when_a_route_module_is_imported_first():
    """ルートを持つ下位モジュールを先に読み込んでも、ルート表の並びは変わらない（部品の `__init__.py` が決まった順に読み込む）。"""
    first = ("sherpa.routers.world_admin.change", "sherpa.routers.extras.ext_keys")
    assert _fresh_table(first) == _GOLDEN.read_text(encoding="utf-8").splitlines()


def test_front_header_golden_drops_only_the_login_user_admin_and_share_routes():
    """前段のヘッダーの形の期待値は、既定の期待値から、自前のログイン・利用者の管理・会話の共有リンクの経路だけを抜いたもの（残りの並びは同じ）。"""
    from sherpa import api
    scope: dict = {}
    exec(_DUMP, scope)
    default = _GOLDEN.read_text(encoding="utf-8").splitlines()
    front = _GOLDEN_FRONT_HEADER.read_text(encoding="utf-8").splitlines()
    skipped_lines, skipped_paths = [], set()
    for router in api._FRONT_HEADER_SKIPPED_ROUTERS:
        skipped_lines += scope["_lines"](router.routes)
        skipped_paths |= {r.path for r in router.routes if getattr(r, "include_in_schema", False)}
    assert skipped_lines and len(set(skipped_lines)) == len(skipped_lines)
    kept_paths = {line.split(" ", 2)[2].rsplit(" ", 1)[0] for line in front if not line.startswith("openapi ")}
    expected_removed = set(skipped_lines) | {f"openapi {p}" for p in skipped_paths - kept_paths}
    assert set(default) - set(front) == expected_removed
    assert [line for line in default if line not in expected_removed] == front


@pytest.mark.slow
def test_front_header_app_registers_no_login_user_admin_or_share_routes():
    """`SHERPA_AUTH_MODE=front_header` で新しいプロセスに読み込んだアプリは、ルート表が期待値と同じで、登録しない経路は 404、残る経路は秘密なしで 401。"""
    assert _fresh_table(env=_FRONT_HEADER_ENV) == _GOLDEN_FRONT_HEADER.read_text(encoding="utf-8").splitlines()
    out = run_script(
        "import json\n"
        "import sherpa.api\n"
        "from fastapi.testclient import TestClient\n"
        "c = TestClient(sherpa.api.app)\n"
        "print(json.dumps([c.post('/auth/login', json={'username': 'u', 'password': 'p'}).status_code,"
        " c.get('/auth/me').status_code, c.get('/admin/users').status_code,"
        " c.get('/share/conversations/x', follow_redirects=False).status_code,"
        " c.get('/users/suggest', params={'q': 'a'}).status_code,"
        " c.get('/conversations').status_code]))\n",
        env=_FRONT_HEADER_ENV, timeout=120.0)
    assert json.loads(out.splitlines()[-1]) == [404, 404, 404, 404, 404, 401]
