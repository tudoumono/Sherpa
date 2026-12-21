"""管理者向けユーザー管理エンドポイント（`GET/POST /admin/users`・`PATCH /admin/users/{uid}`）。
`sherpa.api` を import しない。
設計: docs/design/users.md「役割と管理者の権限」
"""
from __future__ import annotations

import csv
import hmac
import io
import json
import logging
import re
import secrets
import uuid
from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from sherpa import auth, ollama_transition, store
from sherpa.api_models import admin
from sherpa.deps import _current_user, _require_admin, _validate_new_password, ensure_workspace
from sherpa.schemas_admin_users import (
    AdminUserApplied,
    AdminUserCreateResponse,
    AdminUserImportResponse,
    AdminUserPatchResponse,
    AdminUserPreview,
)
from sherpa.store import users as user_store

_log = logging.getLogger("sherpa")

# uid は slug 制約（パストラバーサルと workspace パス注入を防ぐ）。api.py の同名定数と同一定義。
_UID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# router に tags を持たせない（各デコレータの tags と二重になりルート表 golden が一致しなくなる）。
router = APIRouter()


class UserCreateReq(BaseModel):
    uid: str
    display_name: str | None = None
    role: str = "user"
    password: str  # 初期パスワード（平文で受け取り hash して保存）。
    email: str | None = None


class UserPatchReq(BaseModel):
    status: str | None = None       # active / disabled
    role: str | None = None
    password: str | None = None  # パスワード再設定（平文）。
    # キー省略（JSON null 含む）は変更なし。空文字はクリアの明示値として渡り、表示名を空にする。
    display_name: str | None = None


@router.get("/admin/users", tags=["管理者:ユーザー管理"], response_model=admin.AdminUsersListResponse,
            response_model_exclude_unset=True)
def admin_users_list(request: Request):
    """ユーザー一覧を返す（管理者のみ）。"""
    actor = _current_user(request)
    _require_admin(actor)
    users = store.list_users()
    previews = ollama_transition.admin_previews(actor["uid"])
    for user in users:
        if user["uid"] in previews:
            user["legacy_ollama"] = previews[user["uid"]]
    return {"users": users}


@router.post("/admin/users", tags=["管理者:ユーザー管理"], response_model=AdminUserCreateResponse)
def admin_user_create(req: UserCreateReq, request: Request):
    """ユーザーを作成する（管理者のみ）。uid は slug 形式のみ。既存 uid（無効化済み含む）は 409 で拒否する。"""
    actor = _current_user(request)
    _require_admin(actor)
    uid = (req.uid or "").strip()
    if not uid or not _UID_PATTERN.match(uid):
        raise HTTPException(422, "uid は英数字＋._- のみ（先頭は英数字）")
    if req.role not in ("user", "admin"):
        raise HTTPException(422, "role は user / admin のみ")
    if not req.password:
        raise HTTPException(422, "初期パスワードは必須です")
    problem = _validate_new_password(uid, "", req.password, req.password)
    if problem:
        raise HTTPException(422, problem)
    ph = auth.hash_password(req.password)
    try:
        row = store.create_user(uid, email=req.email, display_name=req.display_name,
                                password_hash=ph, role=req.role, status="active")
    except Exception as e:
        try:
            store.audit(actor["uid"], "user.created", "user", f"user:{uid}",
                        outcome="error", reason="db_error",
                        after_state={"uid": uid, "role": req.role},
                        severity="critical")
        except Exception:
            pass
        raise HTTPException(409, f"ユーザー作成に失敗しました: {e}")
    if row is None:
        # 作成専用の `store.create_user` は既存 uid なら None を返す（ON CONFLICT DO NOTHING）ため、上書きせず 409 で拒否する。
        try:
            store.audit(actor["uid"], "user.create_rejected", "user", f"user:{uid}",
                        outcome="deny", reason="uid_exists", severity="warning")
        except Exception:
            pass
        raise HTTPException(409, "このユーザーIDは既に存在します")
    # 個人 workspace ディレクトリを冪等に作成する（無効化でも消さない）。
    try:
        ensure_workspace(uid)
    except Exception as ws_err:
        # workspace 作成の失敗はログだけにする（ユーザー作成自体は成功扱い・初回利用時に再度 ensure）。
        _log.warning("workspace provisioning failed for uid=%s: %s", uid, ws_err)
    audit_recorded = True
    try:
        store.audit(actor["uid"], "user.created", "user", f"user:{uid}",
                    detail={"password_set": True, "created_via": "admin_ui"},
                    outcome="success", severity="critical",
                    after_state={"uid": uid, "email": req.email,
                                 "display_name": req.display_name,
                                 "role": req.role, "status": "active"})
    except Exception:
        _log.critical("audit write failed for user.created")
        # ユーザーは作成済みのため 500 にはせず、記録できなかったことを応答で知らせる。
        audit_recorded = False
    return {"ok": True, "user": row, "audit_recorded": audit_recorded}


_IMPORT_MAX_ROWS = 200
_IMPORT_MAX_BYTES = 1024 * 1024
_IMPORT_COLUMNS = ("uid", "display_name", "email", "role", "password")
_PREVIEW_KEY = secrets.token_bytes(32)


def _csv_rows(raw: bytes, review: bool):
    if len(raw) > _IMPORT_MAX_BYTES:
        raise HTTPException(422, "ファイルが大きすぎます（1 MiB まで）")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(422, "文字コードは UTF-8 にしてください")
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    try:
        fieldnames = reader.fieldnames
    except csv.Error:
        raise HTTPException(422, "CSV の形式が正しくありません（引用符の閉じ忘れなど）")
    # 出力済み CSV の再照合時だけ password 列の省略可（重複・余分な列があると後ろの列の値が使われるため拒否する）
    if sorted(fieldnames or []) != sorted(_IMPORT_COLUMNS) and not (review and fieldnames == list(_IMPORT_COLUMNS[:-1])):
        reason = "見出しはテンプレートまたは出力 CSV と合わせてください" if review else (
            "見出しは " + ",".join(_IMPORT_COLUMNS) + " の 5 列にしてください（重複・余分な列は不可）")
        return JSONResponse(status_code=422, content={"errors": [{"line": 1, "uid": "", "reason": reason}]})
    rows = []
    try:
        for r in reader:
            rows.append((reader.line_num, r))
            if len(rows) > _IMPORT_MAX_ROWS:
                raise HTTPException(422, f"行数が多すぎます（{_IMPORT_MAX_ROWS} 行まで）")
    except csv.Error:
        raise HTTPException(422, f"CSV の形式が正しくありません（{reader.line_num} 行目付近・引用符の閉じ忘れなど）")
    if not rows:
        raise HTTPException(422, "取り込む行がありません")

    return rows


def _csv_preview(rows, users, review=True):
    existing = {u["uid"]: u for u in users}
    owners = {u["email"]: u["uid"] for u in users if u["email"]}
    seen, seen_email = set(), set()
    preview = []
    for line, r in rows:
        uid = (r.get("uid") or "").strip()
        role = (r.get("role") or "").strip()
        password = r.get("password") or ""
        old = existing.get(uid)
        before = {k: old[k] for k in ("display_name", "email", "role", "status")} if old else None
        changes = {}
        for key in ("display_name", "email"):
            value = r.get(key) or ""
            if not old:
                value = value.strip()
            prior = (old or {}).get(key) or ""
            if prior and value == "'" + prior and re.match(r"^\s*[=+@\-＝＋＠－]|^[\t\r\n]", prior):
                value = prior
            if not old or value != prior:
                changes[key] = value or None
        email = changes.get("email", (old or {}).get("email"))
        error = None
        if None in r or None in r.values():
            error = "列の数が見出しと合いません"
        elif not _UID_PATTERN.fullmatch(uid):
            error = "uid は英数字＋._- のみ（先頭は英数字）で入力してください"
        elif uid in seen:
            error = "CSV の中で uid が重複しています"
        elif old and not review:
            error = "このユーザーIDは既に存在します"
        elif email and email in seen_email:
            error = "CSV の中でメールアドレスが重複しています"
        elif email and email in owners and owners[email] != uid:
            error = "このメールアドレスは既に使われています"
        elif role not in ("user", "admin"):
            error = "role は user / admin のみ"
        elif old and role != old["role"]:
            error = "役割の変更はユーザーの編集画面で行ってください"
        elif not old:
            changes["role"] = role
            error = _validate_new_password(uid, "", password, password) if password else "初期パスワードは必須です"
        seen.add(uid)
        if email:
            seen_email.add(email)
        preview.append({"line": line, "uid": uid, "before": before, "changes": changes if not error else {},
                        "ignored_password": bool(old and password), "error": error})
    return preview


def _revision(actor, raw, preview):
    state = json.dumps([actor, preview], sort_keys=True).encode()
    return hmac.digest(_PREVIEW_KEY, state + raw, "sha256").hex()


def _selected_rows(actor, raw, preview, revision, selected):
    chosen = set(selected or [])
    if not chosen or not chosen <= {r["uid"] for r in preview if r["changes"] and not r["error"]}:
        raise HTTPException(422, "反映対象を選び直してください")
    if not hmac.compare_digest(revision.encode(), _revision(actor, raw, preview).encode()):
        raise HTTPException(409, "登録内容または CSV が変わりました。差分を確認し直してください")
    return chosen


@router.post("/admin/users/import", tags=["管理者:ユーザー管理"],
             response_model=AdminUserApplied | AdminUserImportResponse | AdminUserPreview)
def admin_users_import(request: Request, file: Annotated[UploadFile, File()],
                       mode: Annotated[str, Form()] = "create", revision: Annotated[str, Form()] = "",
                       selected: Annotated[list[str] | None, Form()] = None):
    """CSV を新規追加（create）、差分確認（preview）、または選択したユーザーを追加・更新（apply）する。"""
    actor = _require_admin(_current_user(request))["uid"]
    if mode not in ("create", "preview", "apply") or (mode == "create" and (revision or selected)):
        raise HTTPException(422, "取り込み方法が不正です")
    raw = file.file.read(_IMPORT_MAX_BYTES + 1)
    rows = _csv_rows(raw, mode != "create")
    if isinstance(rows, JSONResponse):
        return rows
    preview = _csv_preview(rows, store.list_users(), mode != "create")
    if mode == "preview":
        return {"rows": preview, "revision": _revision(actor, raw, preview)}
    errors = [{"line": r["line"], "uid": r["uid"], "reason": r["error"]} for r in preview if r["error"]]
    if errors:
        return JSONResponse(status_code=422, content={"errors": errors})
    chosen = _selected_rows(actor, raw, preview, revision, selected) if mode == "apply" else set()
    todo = []
    for row, (_, src) in zip(preview, rows):
        if row["before"] is None and (mode == "create" or row["uid"] in chosen):
            todo.append({"uid": row["uid"], **row["changes"], "password_hash": auth.hash_password(src["password"])})
    updates = [row for row in preview if row["before"] is not None and row["uid"] in chosen]
    try:
        if updates:
            user_store.apply_user_import(todo, updates, actor=actor, request_id=uuid.uuid4().hex)
        else:
            store.create_users_bulk(todo)
    except Exception as e:
        _log.warning("user csv import failed: %s", type(e).__name__)
        raise HTTPException(409, "登録内容の競合などにより反映できませんでした。変更はありません。差分を確認し直してください")
    audit_recorded = True
    for t in todo:
        try:
            ensure_workspace(t["uid"])
        except Exception as ws_err:
            _log.warning("workspace provisioning failed for uid=%s: %s", t["uid"], ws_err)
        try:
            store.audit(actor, "user.created", "user", f"user:{t['uid']}",
                        detail={"password_set": True, "created_via": "csv_import"},
                        outcome="success", severity="critical",
                        after_state={"uid": t["uid"], "email": t["email"],
                                     "display_name": t["display_name"],
                                     "role": t["role"], "status": "active"})
        except Exception:
            _log.critical("audit write failed for user.created")
            audit_recorded = False
    result = {"created": len(todo), "uids": [t["uid"] for t in todo], "audit_recorded": audit_recorded}
    if mode == "apply":
        result["updated"] = len(updates)
    return result


class ReleaseOllamaReq(BaseModel, extra="forbid"):
    confirmations: dict[str, str] = Field(min_length=1)


@router.post("/admin/users/release-ollama", tags=["管理者:ユーザー管理"])
def release_ollama(req: ReleaseOllamaReq, request: Request):
    """確認した利用者だけを管理者の調べ方に戻す。"""
    actor = _current_user(request)
    _require_admin(actor)
    try:
        ollama_transition.use_admin_default(actor["uid"], req.confirmations)
    except ValueError:
        raise HTTPException(409, "個人設定または調べ方が変更されました。対象を再確認してください。") from None
    return {"released": len(req.confirmations)}


@router.patch("/admin/users/{uid}", tags=["管理者:ユーザー管理"], response_model=AdminUserPatchResponse)
def admin_user_patch(uid: str, req: UserPatchReq, request: Request):
    """ユーザーの無効化・role 変更・表示名修正・パスワード再設定を行う（管理者のみ）。
    実際に値が変わったフィールドだけを更新する（キー省略・JSON null・現在値と同じ値は変更なし・変更が 0 件なら 422）。
    監査は変わったフィールドの種類ごとに 1 行ずつ記録し、同じ PATCH の行には共通の request_id を付ける。
    """
    actor = _current_user(request)
    _require_admin(actor)
    if not _UID_PATTERN.match(uid):
        raise HTTPException(422, "不正な uid")
    target = store.get_user(uid)
    if not target:
        raise HTTPException(404, "ユーザーが見つかりません")

    if req.status is not None and req.status not in ("active", "disabled"):
        raise HTTPException(422, "status は active / disabled のみ")
    # self-disable チェック（実際に状態が変わるかに関わらず要求を拒否する）。
    if req.status == "disabled" and uid == actor["uid"]:
        try:
            store.audit(actor["uid"], "user.disabled", "user", f"user:{uid}",
                        outcome="deny", reason="self_disable", severity="warning")
        except Exception:
            pass
        raise HTTPException(403, "自分自身を無効化できません")
    if req.role is not None and req.role not in ("user", "admin"):
        raise HTTPException(422, "role は user / admin のみ")

    ph = None
    if req.password is not None:
        problem = _validate_new_password(uid, "", req.password, req.password)
        if problem:
            raise HTTPException(422, problem)
        ph = auth.hash_password(req.password)

    # 実差分だけを抽出する（各要素が upsert 対象フィールド 1 件・対応する監査行 1 件）。
    changes: list[dict] = []
    if req.status is not None and req.status != target["status"]:
        changes.append({
            "field": "status", "value": req.status,
            "action": "user.disabled" if req.status == "disabled" else "user.created",
            "before": {"status": target["status"]}, "after": {"status": req.status},
            "severity": "info",
        })
    if req.role is not None and req.role != target["role"]:
        changes.append({
            "field": "role", "value": req.role, "action": "user.role_changed",
            "before": {"role": target["role"]}, "after": {"role": req.role},
            "severity": "critical" if req.role == "admin" else "info",
        })
    if req.display_name is not None and req.display_name != target["display_name"]:
        changes.append({
            "field": "display_name", "value": req.display_name, "action": "user.display_name_changed",
            "before": {"display_name": target["display_name"]}, "after": {"display_name": req.display_name},
            "severity": "info",
        })
    if req.password is not None:
        changes.append({
            "field": "password_hash", "value": ph, "action": "user.password_reset",
            "before": None, "after": None, "detail": {"password_changed": True},
            "severity": "info",
        })

    if not changes:
        raise HTTPException(422, "変更フィールドがありません")

    # upsert_user は既定で role="user"/status="active" を持つため、未変更の role/status は現在値を渡す。
    safe_updates = {c["field"]: c["value"] for c in changes
                    if c["field"] in ("email", "display_name", "password_hash", "role", "status")}
    if "role" not in safe_updates:
        safe_updates["role"] = target["role"]
    if "status" not in safe_updates:
        safe_updates["status"] = target["status"]
    if "password_hash" in safe_updates:
        # 管理者による再設定は新パスワードを管理者も知っているため、本人の初回ログインで変更を強制する（None なら既存フラグを維持）。
        safe_updates["must_change_password"] = True
    store.upsert_user(uid, **safe_updates)

    # 監査行群は「全部書けるか、1 件も残らないか」にする。主変更（upsert_user）は確定済みで、監査バッチの失敗では取り消さず 200 のまま返す。バッチ全体を 1 つの接続/トランザクションに載せ（`_audit_insert` は呼び出し側のトランザクションを受ける）、失敗したら丸ごとロールバックして、request_id・action 一覧・例外情報を critical ログへ 1 回だけ残す。
    request_id = uuid.uuid4().hex  # 同一 PATCH 内の複数監査行を対応付ける相関 ID。
    audit_recorded = True
    try:
        with store._connect() as c:
            for ch in changes:
                store._audit_insert(c, actor["uid"], ch["action"], "user", f"user:{uid}",
                                    detail=ch.get("detail"),
                                    outcome="success", severity=ch["severity"], request_id=request_id,
                                    before_state=ch["before"], after_state=ch["after"])
    except Exception:
        _log.critical("audit batch write failed for request_id=%s actions=%s",
                      request_id, [ch["action"] for ch in changes], exc_info=True)
        audit_recorded = False
    return {"ok": True, "uid": uid, "audit_recorded": audit_recorded}
