"""前段のサーバーが付けたヘッダーから本人を作る（`SHERPA_AUTH_MODE=front_header` の形）。

秘密・アクセストークン・ヘッダーの値を、ログ・例外の文・監査に出さない。
設計: docs/design/users.md「前段のヘッダーで本人を決める形（`front_header`）」
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
from dataclasses import dataclass, field

from fastapi import HTTPException, Request

from sherpa import store

_log = logging.getLogger("sherpa")

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
# 前段が付けるヘッダー。同じ名前が 2 つ以上届いた要求は断る（どちらが前段の値か決められない）。
_FRONT_HEADERS = ("authorization", "x-slouch-user-id", "x-slouch-org-id", "x-slouch-org-admin", "x-slouch-role",
                  "x-slouch-session-id", "x-slouch-run-id", "x-slouch-access-token")
_UNAUTHORIZED = "認証できません"
_UNAVAILABLE = "利用者の情報を用意できません。しばらくしてからやり直してください"


@dataclass(frozen=True)
class FrontContext:
    """前段が付けた、本人以外の値（`request.state.front_context`）。"""
    org_id: str
    org_admin: bool
    role: str | None
    session_id: str | None
    run_id: str | None
    access_token: str | None = field(default=None, repr=False)


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).digest()


def _secret_matches(authorization: str | None) -> bool:
    """`authorization: Bearer {値}` の値が `SHERPA_AUTH_FRONT_SECRET` と合うか（SHA-256 にしてから定数時間で比べる）。"""
    secret = os.environ.get("SHERPA_AUTH_FRONT_SECRET", "").strip()
    if not secret or not authorization:
        return False
    scheme, _, value = authorization.partition(" ")
    value = value.strip()
    if scheme.lower() != "bearer" or not value:
        return False
    return hmac.compare_digest(_digest(value), _digest(secret))


def _uuid_or_none(value: str | None) -> str | None:
    if value is None or not _UUID.fullmatch(value):
        return None
    return value.lower()


def _deny(reason: str) -> HTTPException:
    _log.warning("front_header: 要求を断りました（%s）", reason)
    return HTTPException(401, _UNAUTHORIZED)


def current_user(request: Request) -> dict:
    """ヘッダーから本人を作る。⓪ 同じ名前のヘッダーの重複 ① 秘密 ② 本人とプロジェクトの ID ③ 利用者の表の行 ④ ほかのヘッダーを `request.state` へ。

    役割は常に user（`x-slouch-org-admin` も利用者の表の行の role/status も見ない）。Cookie は読まない。
    """
    h = request.headers
    if any(len(h.getlist(name)) > 1 for name in _FRONT_HEADERS):
        raise _deny("duplicate_header")
    if not _secret_matches(h.get("authorization")):
        raise _deny("secret")
    uid = _uuid_or_none(h.get("x-slouch-user-id"))
    if uid is None:
        raise _deny("user_id")
    org_id = _uuid_or_none(h.get("x-slouch-org-id"))
    if org_id is None:
        raise _deny("org_id")
    try:
        store.ensure_passwordless_user(uid)
    except Exception as e:
        _log.warning("front_header: 利用者の行を用意できませんでした（%s）", type(e).__name__)
        raise HTTPException(503, _UNAVAILABLE) from None
    request.state.front_context = FrontContext(
        org_id=org_id,
        org_admin=(h.get("x-slouch-org-admin") or "").strip().lower() == "true",
        role=h.get("x-slouch-role"),
        session_id=h.get("x-slouch-session-id"),
        run_id=h.get("x-slouch-run-id"),
        access_token=h.get("x-slouch-access-token"),
    )
    return {"uid": uid, "email": None, "display_name": None, "role": "user",
            "status": "active", "must_change_password": False}
