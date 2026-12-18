"""認証の起動時の状態の記録（初期 admin の用意）と、個人 API キーの起動時の一括削除。"""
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
    """A6（個人 API キー原則）が偽なら、起動のたびに全ユーザーの個人秘密キーを一括削除する。

    `_seed_settings_from_env()` の後に呼ぶ。冪等（削除対象が無ければログしない）。
    """
    from sherpa import keys, store
    log = logging.getLogger("sherpa")
    try:
        if keys.personal_keys_allowed():
            return
        count = store.purge_personal_api_keys(actor="system")
        if count:
            log.info("起動時: personal_api_keys_allowed=false のため個人 API キーを一括削除しました（%d 件）", count)
    except Exception as e:
        log.warning("起動時の個人キー一括削除に失敗しました（DB 不達の可能性）: %s", e)
