"""ユーザー管理 API（sherpa/routers/admin_users.py）の作成・一括追加・変更の応答スキーマ。"""
from __future__ import annotations

from pydantic import BaseModel


class UserCreateRow(BaseModel):
    """ユーザー作成の応答（`last_login_at` を持たない・`UserRow` と別形）。"""
    uid: str
    email: str | None
    display_name: str | None
    role: str
    status: str
    must_change_password: bool


class AdminUserCreateResponse(BaseModel):
    ok: bool
    user: UserCreateRow
    audit_recorded: bool = True


class AdminUserImportResponse(BaseModel):
    created: int
    uids: list[str]
    audit_recorded: bool = True


class AdminUserApplied(AdminUserImportResponse):
    updated: int


class UserImportRow(BaseModel):
    line: int
    uid: str
    before: dict[str, str | None] | None
    changes: dict[str, str | None]
    ignored_password: bool
    error: str | None


class AdminUserPreview(BaseModel):
    rows: list[UserImportRow]
    revision: str


class AdminUserPatchResponse(BaseModel):
    ok: bool
    uid: str
    audit_recorded: bool = True
