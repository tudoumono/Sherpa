from __future__ import annotations

from mock_http import (
    UNHANDLED,
    _json,
    _post_json,
)


# 外部連携 API キー。管理者発行（owner_uid=None）と利用者自己発行（owner_uid=uid）を
# 同じ台帳（ext_keys_store）に積む簡易モック。実サーバと同じくプレーンキーは台帳の行
# には持たせず、発行直後の応答（`_ext_key_created_resp`）にだけ一時的に載せる。
def _ext_key_created_resp(row, plain):
    return {"ok": True, "id": row["id"], "key": plain, "key_prefix": row["key_prefix"],
            "label": row["label"], "created_at": row["created_at"],
            "allowed_worlds": row["allowed_worlds"], "expires_at": row["expires_at"],
            "daily_quota": row["daily_quota"], "client_op_id": row.get("client_op_id"),
            # PART-6: webhook_url 未指定なら secret も null（実サーバと同型）。
            "webhook_url": row.get("webhook_url"),
            "webhook_secret": (f"whsec-mock{row['id']:04d}" if row.get("webhook_url") else None)}

def _ext_key_list_item(row):
    return {"id": row["id"], "key_prefix": row["key_prefix"], "label": row["label"],
            "created_by": row["created_by"], "revoked_by": row["revoked_by"],
            "allowed_worlds": row["allowed_worlds"], "daily_quota": row["daily_quota"],
            "owner_uid": row["owner_uid"], "client_op_id": row.get("client_op_id"),
            "created_at": row["created_at"],
            "revoked_at": row["revoked_at"], "last_used_at": row["last_used_at"],
            "expires_at": row["expires_at"], "call_count": row["call_count"],
            # PART-6: 一覧には有無と host:port のみ（secret は絶対に含めない）。
            "webhook": bool(row.get("webhook_url")),
            "webhook_host": (row["webhook_url"].split("://", 1)[-1].split("/", 1)[0]
                             if row.get("webhook_url") else None)}

def _normalize_client_op_id(v):
    # 実サーバは client_op_id を保存前に標準小文字正準形へ正規化する（大小文字表記の
    # 違いを同じ UUID として扱う）。モックも同じ規則で照合・保存する。
    return v.lower() if v else v

def _ext_key_new(state, body, *, created_by, owner_uid, daily_quota=None):
    """台帳の行（プレーンキーを含まない）とプレーンキーを別々に返す。`daily_quota` は
    呼び出し側が確定した値を渡す（自己発行は既定/上限の解決を呼び出し側で行う）。"""
    next_id = max([r["id"] for r in state.ext_keys_store] + [0]) + 1
    plain = f"sk-ext-mock{next_id:04d}"
    row = {"id": next_id, "key_prefix": plain[:12], "label": body.get("label") or "",
           "created_by": created_by, "owner_uid": owner_uid,
           "allowed_worlds": body.get("allowed_worlds"), "expires_at": body.get("expires_at"),
           "daily_quota": daily_quota,
           "client_op_id": _normalize_client_op_id(body.get("client_op_id")),
           "webhook_url": body.get("webhook_url"),   # PART-6
           "created_at": "2026-08-25T00:00:00+00:00",
           "revoked_at": None, "revoked_by": None, "last_used_at": None, "call_count": 0}
    return row, plain

def _ext_keys_user_allowed(state) -> bool:
    # 実サーバは system_settings.user_api_keys_allowed という単一の真実源を見るが、この
    # モックは管理画面用（system_settings_resp.ext_keys）と個人設定用（settings_resp）の
    # 2つに分かれている（各 e2e が普段どちらか一方だけを `system_settings=`/`settings=` で
    # 上書きするため）。どちらか一方で許可されていれば許可扱いにする。
    return bool((state.system_settings_resp.get("ext_keys") or {}).get("user_api_keys_allowed")) \
        or bool(state.settings_resp.get("user_api_keys_allowed"))

def _ext_keys_quota_cap(state) -> int:
    # 実サーバの `store.resolve_self_issued_daily_quota_cap` に相当（既定/上限・
    # 管理者未設定時のフォールバックは実サーバと同じ100）。
    configured = ((state.system_settings_resp.get("ext_keys") or {})
                 .get("daily_quota_default") or {}).get("configured")
    if configured is None:
        configured = state.settings_resp.get("user_api_keys_daily_quota_default")
    return int(configured) if configured else 100

def _ext_key_client_op_id_conflict(state, cid) -> bool:
    # 実サーバの非NULL部分一意制約（lower() の関数インデックス）に相当（衝突は409・
    # 大小文字表記の違いを区別しない）。
    cid_norm = _normalize_client_op_id(cid)
    return bool(cid_norm) and any(r.get("client_op_id") == cid_norm for r in state.ext_keys_store)


def admin_keys(state, route, request, method, path, query):
    if method == "POST" and path == "/ext/v1/admin/keys":
        body = _post_json(request)
        state.records["ext_key_admin_create"].append(body)
        if state.current_user.get("role") != "admin":
            return _json(route, {"detail": "管理者権限が必要です"}, status=403)
        if _ext_key_client_op_id_conflict(state, body.get("client_op_id")):
            return _json(route, {"detail": "この操作は既に処理されています"}, status=409)
        row, plain = _ext_key_new(state, body, created_by=state.current_user["uid"], owner_uid=None,
                                  daily_quota=body.get("daily_quota"))
        state.ext_keys_store.append(row)
        return _json(route, _ext_key_created_resp(row, plain))
    if method == "POST" and path == "/ext/v1/admin/keys/impact":
        n = state.system_settings_resp["ext_keys"]["self_issued_active_count"]
        return _json(route, {"impact_token": "preview", "affected": [
            {"id": i, "label": "連携", "created_by": "user", "key_prefix": "prefix",
             "lost": ["search"], "kept": [], "revoked": True} for i in range(n)]})
    if method == "GET" and path == "/ext/v1/admin/keys":
        if state.current_user.get("role") != "admin":
            return _json(route, {"detail": "管理者権限が必要です"}, status=403)
        return _json(route, {"keys": [_ext_key_list_item(r) for r in state.ext_keys_store]})
    if method == "DELETE" and path.startswith("/ext/v1/admin/keys/"):
        key_id = int(path.rsplit("/", 1)[-1])
        state.records["ext_key_admin_revoke"].append(key_id)
        if state.current_user.get("role") != "admin":
            return _json(route, {"detail": "管理者権限が必要です"}, status=403)
        row = next((r for r in state.ext_keys_store if r["id"] == key_id), None)
        if row is None:
            return _json(route, {"detail": "キーが見つかりません"}, status=404)
        row["revoked_at"] = row["revoked_at"] or "2026-08-25T00:00:00+00:00"
        return _json(route, {"ok": True, "id": key_id, "revoked_at": row["revoked_at"]})
    if method == "POST" and path == "/ext/v1/admin/keys/recover":
        # 曖昧な発行結果の回復専用（実サーバ: 認証主体・owner_uid・client_op_id を同一条件で
        # 照合する単一の原子的操作・一覧+DELETE の2段構成ではない）。
        body = _post_json(request)
        if state.current_user.get("role") != "admin":
            return _json(route, {"detail": "管理者権限が必要です"}, status=403)
        cid = _normalize_client_op_id(body.get("client_op_id"))
        row = next((r for r in state.ext_keys_store
                   if r.get("client_op_id") == cid and r.get("owner_uid") is None
                   and r["created_by"] == state.current_user["uid"] and not r["revoked_at"]), None)
        if row is None:
            return _json(route, {"found": False, "id": None, "revoked_at": None})
        row["revoked_at"] = row["revoked_at"] or "2026-08-25T00:00:00+00:00"
        return _json(route, {"found": True, "id": row["id"], "revoked_at": row["revoked_at"]})
    return UNHANDLED


def personal_keys(state, route, request, method, path, query):
    if method == "POST" and path == "/ext/v1/keys":
        body = _post_json(request)
        state.records["ext_key_self_create"].append(body)
        if not _ext_keys_user_allowed(state):
            return _json(route, {"detail": "利用者による API キー発行は許可されていません"
                                           "（管理者に確認してください）"}, status=403)
        if _ext_key_client_op_id_conflict(state, body.get("client_op_id")):
            return _json(route, {"detail": "この操作は既に処理されています"}, status=409)
        # 自己発行は管理者統制の既定/上限を適用する（未指定=既定・超過=422・実サーバと同型）。
        cap = _ext_keys_quota_cap(state)
        requested = body.get("daily_quota")
        if requested is not None and requested > cap:
            return _json(route, {"detail": f"1日あたりの呼び出し上限は{cap}件以下で"
                                           "指定してください（管理者の上限）"}, status=422)
        daily_quota = requested if requested is not None else cap
        row, plain = _ext_key_new(state, body, created_by=state.current_user["uid"],
                                  owner_uid=state.current_user["uid"], daily_quota=daily_quota)
        state.ext_keys_store.append(row)
        return _json(route, _ext_key_created_resp(row, plain))
    if method == "GET" and path == "/ext/v1/keys":
        # OFF のときは一覧そのものを見せない（実サーバの4ルート共通ゲートと同じ）。
        if not _ext_keys_user_allowed(state):
            return _json(route, {"detail": "利用者による API キー発行は許可されていません"}, status=403)
        mine = [r for r in state.ext_keys_store if r.get("owner_uid") == state.current_user["uid"]]
        return _json(route, {"keys": [_ext_key_list_item(r) for r in mine], "user_api_keys_permissions": ["search"]})
    if method == "DELETE" and path.startswith("/ext/v1/keys/"):
        key_id = int(path.rsplit("/", 1)[-1])
        state.records["ext_key_self_revoke"].append(key_id)
        if not _ext_keys_user_allowed(state):
            return _json(route, {"detail": "利用者による API キー発行は許可されていません"}, status=403)
        row = next((r for r in state.ext_keys_store
                   if r["id"] == key_id and r.get("owner_uid") == state.current_user["uid"]), None)
        if row is None:
            return _json(route, {"detail": "キーが見つかりません"}, status=404)
        row["revoked_at"] = row["revoked_at"] or "2026-08-25T00:00:00+00:00"
        return _json(route, {"ok": True, "id": key_id, "revoked_at": row["revoked_at"]})
    if method == "POST" and path == "/ext/v1/keys/recover":
        body = _post_json(request)
        if not _ext_keys_user_allowed(state):
            return _json(route, {"detail": "利用者による API キー発行は許可されていません"}, status=403)
        cid = _normalize_client_op_id(body.get("client_op_id"))
        row = next((r for r in state.ext_keys_store
                   if r.get("client_op_id") == cid and r.get("owner_uid") == state.current_user["uid"]
                   and not r["revoked_at"]), None)
        if row is None:
            return _json(route, {"found": False, "id": None, "revoked_at": None})
        row["revoked_at"] = row["revoked_at"] or "2026-08-25T00:00:00+00:00"
        return _json(route, {"found": True, "id": row["id"], "revoked_at": row["revoked_at"]})
    return UNHANDLED
