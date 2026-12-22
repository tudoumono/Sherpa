from __future__ import annotations

from mock_http import (
    UNHANDLED,
    _json,
    _multipart_filename,
    _post_json,
)
from mock_settings import (
    HEALTH_SUMMARY_RESP,
)
from mock_users import (
    _ann_status,
    _filtered_audit_rows,
    auth_me_response,
    workspace_delete_response,
    workspace_upload_response,
)


def health_and_usage(state, route, request, method, path, query):
    if method == "GET" and path == "/auth/me":
        if state.auth_status == 200:
            return _json(route, auth_me_response(state.current_user))
        return _json(route, {"detail": "認証が必要です"}, status=state.auth_status)
    if method == "GET" and path == "/update-wait":
        if state.auth_status != 200:
            return _json(route, {"detail": "認証が必要です"}, status=401)
        return _json(route, {"waiting": False})
    if method == "GET" and path == "/health/summary":
        # nav.js の状態ドットは /auth/me の成否と無関係にポーリングを開始するため、
        # このモックが無いと全ページで 404 → down 表示になってしまう。
        # 実サーバはログイン必須（未ログイン=401）なので auth 状態に忠実に追随する。
        if state.auth_status != 200:
            return _json(route, {"detail": "認証が必要です"}, status=401)
        return _json(route, HEALTH_SUMMARY_RESP)
    if method == "GET" and path == "/admin/health":
        state.records["admin_health"].append(query)
        if state.current_user.get("role") != "admin":
            return _json(route, {"detail": "管理者権限が必要です"}, status=403)
        return _json(route, {"status": "ok", "checked_at": "2026-07-03T09:00:00+00:00",
                             "ttl_seconds": 15, "components": state.health_components_resp})
    if method == "GET" and path == "/admin/ops/background":
        if state.current_user.get("role") != "admin":
            return _json(route, {"detail": "管理者権限が必要です"}, status=403)
        return _json(route, {"system": None, "model": None, "disk": None})
    if method == "GET" and path == "/admin/usage/stats":
        state.records["admin_usage_stats"].append(query)
        if state.current_user.get("role") != "admin":
            return _json(route, {"detail": "管理者権限が必要です"}, status=403)
        return _json(route, state.usage_stats_resp)
    if method == "GET" and path == "/admin/usage/export":
        state.records["admin_usage_export"].append(query)
        if state.current_user.get("role") != "admin":
            return _json(route, {"detail": "管理者権限が必要です"}, status=403)
        return route.fulfill(
            status=200,
            body=b"PK\x05\x06" + b"\x00" * 18,   # 空ZIPの終端シグネチャ（中身の検証はしない）
            headers={
                "content-type": "application/zip",
                "content-disposition": 'attachment; filename="usage-detail-20260601-20260630.zip"',
            },
        )
    return UNHANDLED


def accounts(state, route, request, method, path, query):
    if method == "POST" and path == "/auth/login":
        body = _post_json(request)
        state.records["auth_login"].append(body)
        if state.login_status == 200:
            # S3: 実形状（sherpa/routers/auth.py::auth_login）＝{ok,uid,must_change_password,next}
            # 封筒（旧「user 丸ごと」は撤去）。login.js は must_change_password しか読まないため
            # UI 挙動は不変。
            must_change = bool(state.current_user.get("must_change_password"))
            return _json(route, {"ok": True, "uid": state.current_user["uid"],
                                 "must_change_password": must_change,
                                 "next": "/ui/change-password.html" if must_change else None},
                         headers={"Set-Cookie": "sherpa_session=fake-session; Path=/; HttpOnly; SameSite=Lax"})
        return _json(route, {"detail": "invalid credentials"}, status=state.login_status)
    if method == "POST" and path == "/auth/logout":
        state.records["auth_logout"].append(True)
        return _json(route, {"ok": True})
    if method == "GET" and path == "/admin/users":
        return _json(route, {"users": state.users})
    if method == "POST" and path == "/admin/users":
        body = _post_json(request)
        state.records["admin_users_post"].append(body)
        # RV「バッチ2」4番（2026-07-03）: 既存 uid への「作成」は 409 で拒否する実サーバの挙動を再現。
        if any(row["uid"] == body.get("uid") for row in state.users):
            return _json(route, {"detail": "このユーザーIDは既に存在します"}, status=409)
        created = {"uid": body.get("uid"), "display_name": body.get("display_name") or "",
                   "role": body.get("role") or "user", "status": "active", "last_login_at": None}
        state.users.append(created)
        return _json(route, {"ok": True, "user": created})
    if method == "PATCH" and path.startswith("/admin/users/"):
        uid = path.rsplit("/", 1)[-1]
        body = _post_json(request)
        state.records["admin_users_patch"].append({"uid": uid, **body})
        # USR-1 RV2/RV3: 実サーバは現在値との実差分だけを更新・監査し、差分0件なら422に
        # する。「指定されたか」は is not None で判定する（truthy 判定だと空文字が
        # 「未指定」と誤認され、下の allowlist 検証をすり抜けてしまう）。role/status は
        # 実サーバと同じ allowlist（active/disabled・user/admin）を適用前に検証し、範囲外
        # なら422（実サーバの sherpa/routers/admin_users.py と同じ契約）。password は
        # 差分判定できないため常に「変更」扱い。
        role_in = body.get("role")
        status_in = body.get("status")
        if status_in is not None and status_in not in ("active", "disabled"):
            return _json(route, {"detail": "status は active / disabled のみ"}, status=422)
        if role_in is not None and role_in not in ("user", "admin"):
            return _json(route, {"detail": "role は user / admin のみ"}, status=422)
        changed = False
        for row in state.users:
            if row["uid"] != uid:
                continue
            if status_in is not None and status_in != row.get("status"):
                row["status"] = status_in
                changed = True
            if role_in is not None and role_in != row.get("role"):
                row["role"] = role_in
                changed = True
            if "display_name" in body and body["display_name"] is not None \
                    and body["display_name"] != row.get("display_name"):
                row["display_name"] = body["display_name"]
                changed = True
            if body.get("password"):
                changed = True
        if not changed:
            return _json(route, {"detail": "変更フィールドがありません"}, status=422)
        return _json(route, {"ok": True, "uid": uid})
    return UNHANDLED


def board_and_audit(state, route, request, method, path, query):
    if method == "GET" and path == "/notifications":
        return _json(route, {"notifications": state.notifications_resp})
    if method == "GET" and path == "/announcements":
        include_unpub = (query.get("include_unpublished") or ["false"])[0] == "1"
        rows = state.announcements if include_unpub else [
            a for a in state.announcements if a.get("published", True) and _ann_status(a) == "active"]
        return _json(route, {"announcements": rows})
    if method == "POST" and path == "/admin/announcements":
        body = _post_json(request)
        state.records["announcement_create"].append(body)
        next_id = max([a["id"] for a in state.announcements] + [900]) + 1
        row = {"id": next_id, "author_uid": state.current_user["uid"], "title": body.get("title", ""),
              "body": body.get("body", ""), "category": body.get("category", "notice"),
              "pinned": bool(body.get("pinned", False)), "published": bool(body.get("published", True)),
              "publish_at": body.get("publish_at") or None, "expire_at": body.get("expire_at") or None,
              "created_at": "2026-07-02T00:00:00+00:00", "updated_at": "2026-07-02T00:00:00+00:00"}
        row["status"] = _ann_status(row)
        state.announcements.append(row)
        return _json(route, {"ok": True, "announcement": row})
    if method == "PATCH" and path.startswith("/admin/announcements/"):
        aid = int(path.rsplit("/", 1)[-1])
        body = _post_json(request)
        state.records["announcement_patch"].append({"id": aid, **body})
        row = next((a for a in state.announcements if a["id"] == aid), None)
        if row is None:
            return _json(route, {"detail": "お知らせが見つかりません"}, status=404)
        for k in ("title", "body", "category", "pinned", "published"):
            if k in body and body[k] is not None:
                row[k] = body[k]
        # publish_at/expire_at は書込専用キーと同じ流儀: 未指定=変更しない・""=NULLへクリア。
        for k in ("publish_at", "expire_at"):
            if k in body and body[k] is not None:
                row[k] = body[k] or None
        row["status"] = _ann_status(row)
        return _json(route, {"ok": True, "announcement": row})
    if method == "GET" and path == "/admin/audit":
        state.records["audit_queries"].append(query)
        # S3: 実形状（sherpa/routers/audit_usage.py::admin_audit_list）は rows に
        # count/offset/limit を伴う（旧モックは rows のみ）。
        rows = _filtered_audit_rows(query)
        offset = int((query.get("offset") or ["0"])[0])
        limit = int((query.get("limit") or ["100"])[0])
        return _json(route, {"rows": rows, "count": len(rows), "offset": offset, "limit": limit, "ext_audit_write_failures": 0})
    if method == "GET" and path == "/admin/audit/export":
        state.records["audit_exports"].append(query)
        fmt = (query.get("format") or ["csv"])[0]
        body = "id,action\n1,auth.login\n" if fmt == "csv" else '{"id":1,"action":"auth.login"}\n'
        return route.fulfill(
            status=200,
            body=body,
            headers={
                "content-type": "text/csv" if fmt == "csv" else "application/x-ndjson",
                "content-disposition": f'attachment; filename="sherpa-audit-20260701-120000.{fmt}"',
            },
        )
    return UNHANDLED


def workspace(state, route, request, method, path, query):
    if method == "GET" and path == "/workspace/files":
        return _json(route, {"files": state.workspace_files})
    if method == "POST" and path == "/workspace/files":
        filename = _multipart_filename(request)
        state.records["workspace_uploads"].append({"filename": filename})
        next_id = max([f["id"] for f in state.workspace_files] + [500]) + 1
        state.workspace_files.append({"id": next_id, "rel_path": filename, "size_bytes": 18,
                                "created_at": "2026-07-01T10:00:00+00:00",
                                "expires_at": "2026-07-08T10:00:00+00:00"})
        return _json(route, workspace_upload_response(next_id, filename))
    if method == "DELETE" and path.startswith("/workspace/files/"):
        file_id = int(path.rsplit("/", 1)[-1])
        state.records["workspace_delete"].append(file_id)
        deleted = next((f for f in state.workspace_files if f["id"] == file_id), None)
        state.workspace_files[:] = [f for f in state.workspace_files if f["id"] != file_id]
        return _json(route, workspace_delete_response(file_id, (deleted or {}).get("rel_path", "")))
    if method == "GET" and path == "/documents/download":
        state.records["doc_downloads"].append(query)
        rel = (query.get("rel") or ["file.md"])[0]
        name = rel.rsplit("/", 1)[-1]
        return route.fulfill(
            status=200,
            body="# 原本（モック）\n本文はテスト用のダミーです。",
            headers={"content-type": "text/markdown; charset=utf-8",
                     "content-disposition": f'attachment; filename="{name}"'},
        )
    # P1-c（Codex 強化計画 Phase1）: 「作成したファイル」カードの DL リンク先。
    if method == "GET" and path.startswith("/workspace/files/") and path.endswith("/download"):
        state.records["workspace_downloads"].append(path)
        fid = path.split("/")[-2]
        return route.fulfill(
            status=200,
            body="Codex が作成したファイル（モック本文）",
            headers={"content-type": "application/octet-stream",
                     "content-disposition": f'attachment; filename="created_{fid}.bin"'},
        )
    return UNHANDLED
