"""自己発行キーの権限変更とキーの交換。"""
from __future__ import annotations

import hashlib
import json
from typing import Literal

from .db import _connect, _ensure

Permission = Literal["convert", "search", "doc", "codex"]
PERMISSIONS = "user_api_keys_permissions"
ALLOWED = "user_api_keys_allowed"


class ImpactChanged(Exception):
    """確認内容が保存時の対象と一致しない。"""


def policy(c):
    return {row["key"]: row["value"] for row in c.execute(
        "SELECT key,value FROM system_settings WHERE key IN (%s,%s)", (ALLOWED, PERMISSIONS)
    ).fetchall()}


def impact(c, allowed, permissions, *, lock=False):
    rows = c.execute(
        "SELECT id,label,key_prefix,created_by,permissions,revision FROM api_keys "
        "WHERE owner_uid IS NOT NULL AND revoked_at IS NULL ORDER BY id"
        + (" FOR UPDATE" if lock else "")
    ).fetchall()
    return describe(rows, allowed, permissions)


def describe(rows, allowed, permissions):
    affected = []
    for row in rows:
        current = set(row["permissions"] or [])
        kept = current.intersection(permissions) if allowed else set()
        if allowed and current == kept:
            continue
        affected.append({
            **{k: row[k] for k in ("id", "label", "created_by", "key_prefix", "revision")},
            "lost": sorted(current - kept), "kept": sorted(kept), "revoked": not allowed,
        })
    data = json.dumps([allowed, sorted(permissions), affected], sort_keys=True).encode()
    return {"impact_token": hashlib.sha256(data).hexdigest(), "affected": affected}


def preview(allowed, permissions):
    _ensure()
    with _connect() as c:
        return impact(c, allowed, permissions)


def enforce(c, actor, token):
    from sherpa import store

    settings = policy(c)
    allowed = bool(settings.get(ALLOWED))
    plan = impact(c, allowed, settings.get(PERMISSIONS) or [], lock=True)
    if (token is not None or plan["affected"]) and plan["impact_token"] != token:
        raise ImpactChanged
    if not allowed:
        return
    for item in plan["affected"]:
        c.execute("UPDATE api_keys SET permissions=%s, revision=revision+1 WHERE id=%s",
                  (item["kept"], item["id"]))
        store._audit_insert(c, actor, "ext_api.permissions_reduced", "api_key", str(item["id"]),
                            detail=item, severity="warning")


def rotate(key_id, actor, admin, revision, op_id, digest, prefix):
    from sherpa import store

    from .api_keys import _USER_KEY_LOCK

    _ensure()
    with _connect() as c:
        c.execute("SELECT pg_advisory_xact_lock(%s)", (_USER_KEY_LOCK,))
        if not admin and not policy(c).get(ALLOWED):
            return None
        row = c.execute(
            "UPDATE api_keys SET key_hash=%s,key_prefix=%s,revision=revision+1,rotation_id=%s "
            "WHERE id=%s AND created_by=%s AND owner_uid IS NOT DISTINCT FROM %s::text "
            "AND revision=%s AND revoked_at IS NULL AND permissions IS NOT NULL "
            "AND (expires_at IS NULL OR expires_at>clock_timestamp()) "
            "AND rotation_id IS DISTINCT FROM %s RETURNING id,owner_uid,revision",
            (digest, prefix, op_id, key_id, actor, None if admin else actor, revision, op_id)
        ).fetchone()
        if row:
            store._audit_insert(c, actor, "ext_api.key_rotated", "api_key", str(key_id),
                                detail=dict(row), severity="warning")
        return row


def migrate(key_id: int, actor: str, revision: int, permissions: list[Permission]) -> bool:
    """未移行の有効なキーにだけ、確認した機能を一度だけ割り当てる。"""
    from sherpa import store

    from .api_keys import _USER_KEY_LOCK

    _ensure()
    with _connect() as c:
        c.execute("SELECT pg_advisory_xact_lock(%s)", (_USER_KEY_LOCK,))
        settings = policy(c)
        allowed = settings.get(ALLOWED) and set(permissions) <= set(settings.get(PERMISSIONS) or [])
        row = c.execute(
            "UPDATE api_keys SET permissions=%s, revision=revision+1 "
            "WHERE id=%s AND revision=%s AND permissions IS NULL AND revoked_at IS NULL "
            "AND (expires_at IS NULL OR expires_at>clock_timestamp()) "
            "AND (%s OR (webhook_url IS NOT NULL AND webhook_secret IS NOT NULL)) "
            "AND (owner_uid IS NULL OR %s) RETURNING id,created_by,owner_uid,permissions,revision",
            (permissions, key_id, revision, bool(permissions), bool(allowed)),
        ).fetchone()
        if not row:
            return False
        store._audit_insert(c, actor, "ext_api.key_migrated", "api_key", str(key_id),
                            detail=dict(row), severity="warning")
        return True
