"""APIキーの権限変更の確認、再発行、既存キーへの権限割り当て。"""
from __future__ import annotations

import uuid

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field, StrictInt

from sherpa.ext import auth
from sherpa.store import key_policy

from . import base


class KeyImpactReq(BaseModel):
    user_api_keys_allowed: bool
    user_api_keys_permissions: list[key_policy.Permission]


@base.extras_router.post("/ext/v1/admin/keys/impact", tags=["管理者:外部APIキー"])
def key_impact(req: KeyImpactReq, request: Request):
    base._require_admin(base._current_user(request))
    return key_policy.preview(req.user_api_keys_allowed, sorted(set(req.user_api_keys_permissions)))


class RotateReq(BaseModel):
    revision: StrictInt = Field(ge=0, le=2**63-1)
    client_op_id: uuid.UUID


def _rotate(req, request, key_id, *, admin):
    u = base._current_user(request)
    if admin:
        base._require_admin(u)
    else:
        auth.require_user_api_keys_allowed()
    plain = auth._generate_key()
    row = key_policy.rotate(key_id, u["uid"], admin, req.revision, str(req.client_op_id),
                            auth._hash_key(plain), plain[:12])
    if not row:
        raise HTTPException(409, "再発行できません。一覧を更新し、状態と発行者を確認してください。")
    return {"ok": True, "key": plain, "key_prefix": plain[:12], "id": row["id"]}


@base.extras_router.post("/ext/v1/admin/keys/{key_id}/rotate", tags=["管理者:外部APIキー"])
def admin_rotate(req: RotateReq, key_id: int, request: Request):
    return _rotate(req, request, key_id, admin=True)


@base.extras_router.post("/ext/v1/keys/{key_id}/rotate", tags=["外部連携API"])
def self_rotate(req: RotateReq, key_id: int, request: Request):
    return _rotate(req, request, key_id, admin=False)


class KeyMigrationReq(BaseModel):
    revision: StrictInt = Field(ge=0, le=2**63-1)
    permissions: list[key_policy.Permission] = Field(max_length=4)
    webhook_only: bool = Field(default=False, strict=True)


@base.extras_router.post("/ext/v1/admin/keys/{key_id}/migrate", tags=["管理者:外部APIキー"])
def migrate_key(req: KeyMigrationReq, key_id: int, request: Request):
    admin = base._require_admin(base._current_user(request))
    if req.webhook_only == bool(req.permissions):
        raise HTTPException(422, "機能または取り込み通知専用のどちらかを指定してください。")
    if not key_policy.migrate(key_id, admin["uid"], req.revision, sorted(set(req.permissions))):
        raise HTTPException(409, "移行できません。一覧を更新し、キーの状態と利用者の発行権限を確認してください。")
    return {"ok": True}
