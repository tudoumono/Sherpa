"""認証の応答の型。"""
from __future__ import annotations

from pydantic import BaseModel


# ===== 認証（sherpa/routers/auth.py） =====

class AuthMeResponse(BaseModel):
    """現在のログインユーザー（GET /auth/me）。"""
    uid: str
    email: str | None
    display_name: str | None
    role: str
    must_change_password: bool
    auth_disabled: bool


class AuthLoginResponse(BaseModel):
    """ログイン結果（POST /auth/login）。"""
    ok: bool
    uid: str
    must_change_password: bool
    next: str | None


class OkResponse(BaseModel):
    """`{"ok": true}` のみを返すエンドポイント共通形。"""
    ok: bool
