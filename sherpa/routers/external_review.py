"""組織で確認する旧版からの送信経路。"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, StrictBool

from sherpa.deps import _current_user, _require_admin
from sherpa.store import db, external_decisions, settings

router = APIRouter(prefix="/admin/ai")


class ExternalReviewDecision(BaseModel, extra="forbid"):
    action: Literal["approve", "keep_local", "revoke", "convert_simple"]
    revision: str = Field(min_length=1, max_length=64)
    confirmed: StrictBool


@router.get("/external-review")
def external_review(request: Request):
    _require_admin(_current_user(request))
    db._ensure()
    with db._connect() as conn:
        return external_decisions.preview(conn)


@router.put("/external-review")
def change_external_review(req: ExternalReviewDecision, request: Request):
    admin = _require_admin(_current_user(request))
    if not req.confirmed:
        raise HTTPException(422, "対象の処理と利用者への影響を確認してください。")
    db._ensure()
    try:
        with db._connect() as conn:
            external_decisions.apply_decision(conn, req.action, admin["uid"], revision=req.revision)
            result = external_decisions.preview(conn)
    except external_decisions.Refused as exc:
        raise HTTPException(409, str(exc)) from exc
    settings._invalidate_system_settings_cache()
    return result
