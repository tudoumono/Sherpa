"""運用アシスタントの承認を、設定変更と同じトランザクションで失効・監査する。"""
from __future__ import annotations

import hashlib
import json

from . import _settings_update as settings


def expire(conn, updates: dict) -> None:
    """接続先を変更して元に戻しても、以前の承認を復活させない。"""
    from sherpa import ops_approval as ops

    endpoint = (*settings._OPENAI_KEY_TARGET_INPUT_KEYS, "openai_api_version")
    if not updates.keys() & {*endpoint, ops.MODEL_KEY, "ai_registry"} or ops.APPROVAL_KEY in updates:
        return
    grant = settings._system_settings_snapshot(conn, [ops.APPROVAL_KEY])[ops.APPROVAL_KEY]
    if grant is None:
        return
    bound = grant.get("binding") if isinstance(grant, dict) else None
    current = settings._system_settings_snapshot(conn, endpoint)
    if (not ops.matches_endpoint(bound, current) or not ops.matches_endpoint(bound, {**current, **updates})
            or updates.get(ops.MODEL_KEY, bound) != bound
            or ("ai_registry" in updates and not ops.selectable(
                updates["ai_registry"] or {}, "cloud", bound.get("model")))):
        updates[ops.APPROVAL_KEY] = None


def audit(conn, uid, before: dict, updates: dict) -> None:
    """承認・撤回と専用指定の変更を記録する。接続情報そのものは残さない。"""
    from sherpa import ops_approval as ops, store

    if ops.APPROVAL_KEY not in updates and ops.MODEL_KEY not in updates:
        return
    old = before.get(ops.APPROVAL_KEY)
    new = updates.get(ops.APPROVAL_KEY)
    if new:
        action = "approved"
    elif old:
        action = "revoked"
    elif ops.MODEL_KEY in updates:
        action = "selected" if updates[ops.MODEL_KEY] else "reset"
    else:
        return
    detail = {"change": action}
    for name, data in (("previous", before), ("current", updates)):
        grant = data.get(ops.APPROVAL_KEY)
        choice = data.get(ops.MODEL_KEY) or (grant.get("binding") if isinstance(grant, dict) else None)
        if choice:
            detail[name] = hashlib.sha256(json.dumps(choice, sort_keys=True).encode()).hexdigest()
    store._audit_insert(conn, uid, "admin.ops." + action, "system_settings", ops.MODEL_KEY,
                        detail=detail, severity="warning")
