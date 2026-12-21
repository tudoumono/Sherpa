"""管理者のリソース・動作確認。"""
from __future__ import annotations

import psycopg
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool

from sherpa import ops_background, ops_checks, ops_resources
from sherpa.deps import _current_user, _require_admin

router = APIRouter(prefix="/admin/ops", tags=["管理者:システム"])


class Checks(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=100)
    include_paid: StrictBool = False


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


@router.get("/checks")
def checks(request: Request):
    _require_admin(_current_user(request))
    return {"checks": ops_checks.catalog(), "history": ops_checks.history()}


@router.post("/checks", responses={202: {"description": "動作確認を受け付けました"}})
def execute(body: Checks, request: Request, background: bool = False):
    user = _require_admin(_current_user(request))
    try:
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
