"""認証の起動時の状態の記録（初期 admin の用意）。"""
from __future__ import annotations

import logging

from sherpa import auth, store
from sherpa.deps import _ensure_initial_admin

from . import common


_auth_startup_audited = False


def _auth_bootstrap_on_startup():
    """認証の起動時状態をDBへ記録する（DB不可ならログのみ）。lifespan が起動時に呼ぶ。"""
    global _auth_startup_audited
    if _auth_startup_audited:
        return
    _auth_startup_audited = True
    try:
        if auth.front_header_mode():
            store.audit("system:startup", "auth.front_header_mode", "system", "auth",
                        detail={"env": "SHERPA_AUTH_MODE"},
                        outcome="success", severity="info")
        elif auth.auth_disabled():
            store.audit("system:startup", "auth.disabled_mode", "system", "auth",
                        detail={"env": "SHERPA_AUTH_DISABLED"},
                        outcome="success", severity="warning")
        else:
            _ensure_initial_admin()
    except Exception as e:
        common._log.warning("auth startup audit/bootstrap skipped: %s", e)


def _purge_personal_keys_if_disabled_on_startup():
    """旧起動手順との互換用。個人キーが残る場合も件数だけを通知する。"""
    try:
        count = store.count_users_with_personal_keys()
        if count:
            logging.getLogger("sherpa").warning("廃止済みの個人 API キーを保持しています（%d 件）", count)
    except Exception:
        common._log.warning("個人 API キーの保有件数を確認できません")
