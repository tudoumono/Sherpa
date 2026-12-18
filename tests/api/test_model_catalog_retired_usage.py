"""使えるモデル（PUT /admin/settings の `model_catalog`）を前の版の DB から引き継いだとき。要 Postgres。DB 不可は SKIP。"""
from __future__ import annotations

import copy

from test_system_settings import _clean_system_settings, _put, admin, admin_pair  # noqa: F401

from sherpa import model_catalog, store


def _old_seed(extract_default: str) -> dict:
    body = copy.deepcopy(model_catalog._DEFAULT_CATALOG)
    for usage in model_catalog.RETIRED_USAGES:
        body["openai"][usage] = {"allowed": ["gpt-5.4-mini"], "default": "gpt-5.4-mini"}
    body["openai"]["extract"] = {"allowed": [extract_default], "default": extract_default}
    body["openai"]["render"] = {"allowed": [], "default": ""}
    return body


def test_old_catalog_saves_and_carries_extract_to_render(admin):
    """前の版が種まきした撤去済みの用途が入った保存は通し、extract のデプロイ名を render へ写して保存する。"""
    r = _put(admin, {"model_catalog": _old_seed("my-azure-deploy")})
    assert r.status_code == 200, r.text
    saved = store.get_system_settings()["model_catalog"]
    assert not any(u in saved["openai"] for u in model_catalog.RETIRED_USAGES)
    assert saved["openai"]["render"]["default"] == "my-azure-deploy"
    view = admin.get("/admin/settings").json()["model_catalog"]
    assert view["effective"]["openai"]["render"]["default"] == "my-azure-deploy"


def test_view_of_old_db_matches_effective_value(admin):
    """前の版の DB をそのまま読んだ画面の値と実効値が、どちらも extract のデプロイ名になる（保存の前でも一致する）。"""
    store.set_system_settings("admin", {"model_catalog": _old_seed("my-azure-deploy")})
    view = admin.get("/admin/settings").json()["model_catalog"]
    assert view["configured"]["openai"]["render"]["default"] == "my-azure-deploy"
    assert view["effective"]["openai"]["render"]["default"] == "my-azure-deploy"
    assert "extract" not in view["configured"]["openai"]


def test_unknown_usage_still_rejected(admin):
    body = copy.deepcopy(model_catalog._DEFAULT_CATALOG)
    body["openai"]["nonexistent"] = {"allowed": ["gpt-4o-mini"], "default": "gpt-4o-mini"}
    r = _put(admin, {"model_catalog": body})
    assert r.status_code == 422, r.text
    assert "nonexistent" in r.text
