"""外部連携 API キー管理の応答の型。"""
from __future__ import annotations

from pydantic import BaseModel


# ---- 外部連携 API キー管理（POST/GET/DELETE /ext/v1/admin/keys・POST/GET/DELETE /ext/v1/keys で共通の形） ----

class ExtKeyCreatedResponse(BaseModel):
    """発行直後のレスポンス（プレーンキーを含み、このレスポンスでのみ返す）。

    `webhook_secret` もこのレスポンスでのみ平文で返す（`webhook_url` を指定したときだけ非 null）。
    """
    ok: bool
    id: int
    permissions: list[str]
    key: str
    key_prefix: str
    label: str
    created_at: str
    allowed_worlds: list[str] | None
    expires_at: str | None
    daily_quota: int | None
    client_op_id: str | None
    webhook_url: str | None
    webhook_secret: str | None


class ExtKeyListItem(BaseModel):
    """キー一覧の1行（プレーンキーは含めない）。`webhook` は Webhook 登録の有無、`webhook_host` は宛先の host:port のみ。"""
    id: int
    key_prefix: str
    label: str
    display_name: str | None
    revision: int
    can_rotate: bool
    permissions: list[str] | None
    created_by: str
    revoked_by: str | None
    allowed_worlds: list[str] | None
    daily_quota: int | None
    owner_uid: str | None
    client_op_id: str | None
    created_at: str
    revoked_at: str | None
    last_used_at: str | None
    expires_at: str | None
    call_count: int
    webhook: bool
    webhook_host: str | None


class ExtKeyListResponse(BaseModel):
    user_api_keys_permissions: list[str]
    keys: list[ExtKeyListItem]


class ExtKeyRevokeResponse(BaseModel):
    ok: bool
    id: int
    revoked_at: str


class ExtKeyRecoverResponse(BaseModel):
    """曖昧な発行結果の回復用エンドポイントの応答。`found=True` のときだけ実際に失効している。"""
    found: bool
    id: int | None
    revoked_at: str | None
