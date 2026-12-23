"""管理者のリソース・動作確認。"""
from __future__ import annotations

import logging
from typing import Literal

import psycopg
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool

from sherpa import ops_background, ops_checks, ops_resources, store
from sherpa.providers.codex import tool_env
from sherpa.deps import _current_user, _require_admin

router = APIRouter(prefix="/admin/ops", tags=["管理者:システム"])


class ModelTarget(BaseModel, extra="forbid"):
    connection: str
    model: str
    use: Literal["embed", "rerank"]


class Checks(BaseModel):
    ids: list[str] = Field(default=[], min_length=1, max_length=100)
    include_paid: StrictBool = False
    models: list[ModelTarget] = Field(default=[], min_length=1, max_length=100)
    revision: str = ""
    approved: StrictBool = False


@router.get("/resources")
def resources(request: Request):
    _require_admin(_current_user(request))
    return ops_resources.snapshot()


@router.get("/disk")
def disk(request: Request):
    _require_admin(_current_user(request))
    try:
        return ops_resources.disk_usage()
    except ops_resources.Measuring as exc:
        raise HTTPException(409, str(exc))


@router.post("/disk", status_code=202)
def measure_disk(request: Request):
    user = _require_admin(_current_user(request))
    try:
        return ops_background.start_disk(user["uid"])
    except ops_resources.Measuring as exc:
        raise HTTPException(409, str(exc))


@router.get("/background")
def background_status(request: Request, response: Response):
    _require_admin(_current_user(request))
    response.headers["Cache-Control"] = "no-store"
    return ops_background.status()


@router.post("/background/{run_id}/cancel")
def cancel_background(run_id: str, request: Request):
    user = _require_admin(_current_user(request))
    run = ops_background.cancel(run_id, user["uid"])
    if not run:
        raise HTTPException(409, "実行中の処理がありません")
    return run


def _model_checks(settings):
    """確認できる登録モデル。使用状況を読めなくても、一覧とほかの動作確認は止めない。"""
    from sherpa.routers.extras import ai_registry

    targets = ai_registry.infinity_connections.check_targets
    uses, unknown = [], False
    if targets(settings):
        try:
            uses, unknown = ai_registry.embed_uses(settings)
        except Exception as exc:
            logging.getLogger(__name__).warning("登録モデルの使用状況を確認できません error=%s", type(exc).__name__)
            unknown = True
    return {"revision": ai_registry._revision(settings), "targets": targets(settings, uses, unknown)}


@router.get("/checks")
def checks(request: Request):
    _require_admin(_current_user(request))
    settings = store.get_system_settings()
    disabled = tool_env.disabled_names(settings)
    items = ops_checks.catalog()
    for item in items:
        if item["path"] == "tools":
            item["enabled"] = item["id"].split(".", 1)[1] not in disabled
    from sherpa.publication import recheck_diagnostics

    models = _model_checks(settings)
    warnings = []
    history = []
    offer = None
    try:
        history = ops_checks.history(warnings=warnings)
        if not warnings:
            offer = recheck_diagnostics.offer(history)
    except Exception:
        warnings.append("実行履歴または再確認の情報を取得できませんでした。")
    result = {"checks": items, "models": models, "history": history, "source_recheck": offer}
    if warnings:
        result["warning"] = warnings[0]
    return result


class ToolSwitch(BaseModel):
    name: str
    enabled: StrictBool


@router.post("/tools")
def set_tool_enabled(body: ToolSwitch, request: Request):
    user = _require_admin(_current_user(request))
    if body.name not in tool_env.LABELS:
        raise HTTPException(422, "追加の道具を選び直してください")

    def change(previous):
        disabled = set(previous or [])
        if body.enabled:
            disabled.discard(body.name)
        else:
            disabled.add(body.name)
        return sorted(disabled) or None

    store.modify_system_setting(user["uid"], tool_env.DISABLED_KEY, change)
    return {"enabled": body.enabled}


def _start_models(body, uid):
    """選んだ登録モデルだけを確かめる。使用中・全登録の一括も、画面が一覧から選んだ組を渡す。"""
    from sherpa.routers.extras import ai_registry

    infinity_connections = ai_registry.infinity_connections
    settings = ai_registry._current(body.revision)
    if not body.approved:
        raise HTTPException(422, "確認する対象と送信先を確認してください。")
    items = infinity_connections.check_items(settings, [(t.connection, t.model, t.use) for t in body.models])
    return ops_background.start_checks([], False, uid, settings=settings, items=items,
                                       on_complete=lambda run: infinity_connections.record_checks(settings, uid, run))


@router.post("/checks", responses={202: {"description": "動作確認を受け付けました"}})
def execute(body: Checks, request: Request, background: bool = False):
    user = _require_admin(_current_user(request))
    if bool(body.ids) == bool(body.models):
        raise HTTPException(422, "確認項目か登録モデルのどちらかを選んでください。")
    if body.models and not background:
        raise HTTPException(422, "登録モデルの確認はバックグラウンドで実行してください。")
    try:
        if body.models:
            return JSONResponse(_start_models(body, user["uid"]), status_code=202)
        if background:
            run = ops_background.start_checks(body.ids, body.include_paid, user["uid"])
            return JSONResponse(run, status_code=202)
        return ops_checks.run_checks(body.ids, body.include_paid, user["uid"])
    except ops_checks.Busy:
        raise HTTPException(409, "ほかの動作確認が実行中です")
    except ValueError:
        raise HTTPException(422, "確認項目を選び直してください")
    except (psycopg.Error, OSError, RuntimeError):
        raise HTTPException(503, "動作確認を完了できません。設定と監査記録をご確認ください")
