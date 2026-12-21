"""管理者のユーザー管理・監査ログの応答の型。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from . import base


# ===== 管理者:ユーザー管理（sherpa/routers/admin_users.py） =====

class UserRow(BaseModel):
    """ユーザー一覧（GET /admin/users）の1行。"""
    uid: str
    email: str | None
    display_name: str | None
    role: str
    status: str
    must_change_password: bool
    last_login_at: base.WireDateTime | None
    legacy_ollama: dict[str, str] | None = None


class AdminUsersListResponse(BaseModel):
    users: list[UserRow]


# ===== 管理者:監査ログ（sherpa/routers/audit_usage.py） =====

class AuditRow(BaseModel):
    """監査ログ（GET /admin/audit）の1行。値は自由形式 JSON を含む。"""
    id: int
    actor_user_id: str | None
    action: str
    resource_type: str | None
    resource_id: str | None
    detail: Any
    outcome: str | None
    reason: str | None
    severity: str | None
    request_id: str | None
    session_id: str | None
    ip_hash: str | None
    user_agent: str | None
    before_state: Any
    after_state: Any
    created_at: base.WireDateTime


class AdminAuditListResponse(BaseModel):
    rows: list[AuditRow]
    count: int
    offset: int
    limit: int
    ext_audit_write_failures: int = 0
