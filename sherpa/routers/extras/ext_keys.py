"""外部連携 API キーの発行・一覧・失効・回復（管理者と利用者本人）。"""
from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field, StrictInt, field_validator

from sherpa import store, webhooks, worlds
from sherpa.api_models import api_keys
from sherpa.ext import audit, auth, request_id
from sherpa.store import key_policy

from . import base


def _normalize_world_list_field(v: list[str] | None) -> list[str] | None:
    """`allowed_worlds` の形式検証（識別子として妥当か・重複除去）。`ExtKeyCreateReq`・`ExtSelfKeyCreateReq` の field_validator が共用する（実在検証は各ハンドラ側）。None（未指定）はそのまま返す＝全 world 許可。"""
    if v is None:
        return v
    for w in v:
        if not worlds.valid_world(w):
            raise ValueError(f"world 識別子が不正です: {w}")
    seen, out = set(), []  # 重複除去（順序維持）。
    for w in v:
        if w not in seen:
            seen.add(w)
            out.append(w)
    return out


# daily_quota の上限。DB の CHECK 制約より先に 422 にして、整数オーバーフロー起因の 500 を防ぐ。
_DAILY_QUOTA_MAX = 1_000_000

def _validate_client_op_id_format(v: str) -> str:
    """`client_op_id` を UUID として解析し、標準の小文字正準形（8-4-4-4-12・ハイフン区切り）へ正規化する。DB の非NULL部分一意制約（`api_keys_client_op_id_unique`）と組み合わせて「この 1 回の発行操作」を一意に指すため、任意の自由文字列は受け付けず、大小文字違いも正準形に揃えて一意制約と回復時の照合を迂回できないようにする。"""
    try:
        return str(uuid.UUID(v))
    except (ValueError, AttributeError, TypeError) as e:
        raise ValueError("client_op_id は UUID 形式（例: 123e4567-e89b-12d3-a456-426614174000）で"
                         "指定してください") from e


class ExtKeyCreateReq(BaseModel):
    """外部連携 API キーの発行リクエスト（/ext/v1・admin のみ）。"""
    permissions: list[key_policy.Permission] = Field(min_length=1, max_length=4)
    label: str = Field(min_length=1, max_length=100)
    # world スコープ（オプトイン）。未指定/null＝全 world 許可、空リスト＝どの world にもアクセスできないキー。形式検証はここ、実在検証は `ext_key_create` 側。
    allowed_worlds: list[str] | None = None
    # 有効期限（ISO 8601 文字列）と日次クォータ（任意・1〜_DAILY_QUOTA_MAX の整数）。いずれも省略/null＝無期限・無制限。
    expires_at: str | None = None
    daily_quota: StrictInt | None = Field(default=None, ge=1, le=_DAILY_QUOTA_MAX)
    # 発行 UI が生成する相関トークン（任意・秘密ではない・UUID 形式のみ）。POST 応答が失われた場合に、UI が回復エンドポイント（`ext_key_recover`）でこの値を照合して自動失効する。
    client_op_id: str | None = Field(default=None, max_length=100)
    # Webhook 通知の宛先 URL（取り込み run の terminal 化を受け取る）。未指定/null＝Webhook 無効。意味検証（http/https・宛先ポリシー）は `ext_key_create` 側（`webhooks.assert_webhook_url_allowed`）。
    webhook_url: str | None = Field(default=None, max_length=2048)

    @field_validator("allowed_worlds")
    @classmethod
    def _v_allowed_worlds(cls, v):
        return _normalize_world_list_field(v)

    @field_validator("client_op_id")
    @classmethod
    def _v_client_op_id(cls, v):
        return v if v is None else _validate_client_op_id_format(v)

    @field_validator("webhook_url")
    @classmethod
    def _v_webhook_url(cls, v):
        return v.strip() if isinstance(v, str) and v.strip() else None


class ExtSelfKeyCreateReq(BaseModel):
    """利用者本人による外部連携 API キー発行のリクエスト。`system_settings.user_api_keys_allowed` が true のときのみ受理される。"""
    permissions: list[key_policy.Permission] = Field(min_length=1, max_length=4)
    label: str = Field(min_length=1, max_length=100)
    # 本人がアクセスできる範囲の部分集合に強制する（`_enforce_self_world_scope` が `worlds.accessible_world_ids` で検証）。ここでは形式検証のみ（`ExtKeyCreateReq` と同型）。
    allowed_worlds: list[str] | None = None
    expires_at: str | None = None
    # 未指定/null は管理者の現在の既定を適用し、指定値が現在の上限を超える場合は 422 にする（確定は `store.insert_api_key` がロック内で DB から再読して行う・ここでは型検証のみ）。
    daily_quota: StrictInt | None = Field(default=None, ge=1, le=_DAILY_QUOTA_MAX)
    client_op_id: str | None = Field(default=None, max_length=100)
    # `ExtKeyCreateReq.webhook_url` と同型（自己発行キーにも使える）。
    webhook_url: str | None = Field(default=None, max_length=2048)

    @field_validator("allowed_worlds")
    @classmethod
    def _v_allowed_worlds(cls, v):
        return _normalize_world_list_field(v)

    @field_validator("webhook_url")
    @classmethod
    def _v_webhook_url(cls, v):
        return v.strip() if isinstance(v, str) and v.strip() else None

    @field_validator("client_op_id")
    @classmethod
    def _v_client_op_id(cls, v):
        return v if v is None else _validate_client_op_id_format(v)


class ExtKeyRecoverReq(BaseModel):
    """曖昧な発行結果（POST 応答が届かなかった等）の回復リクエスト。"""
    client_op_id: str = Field(min_length=1, max_length=100)

    @field_validator("client_op_id")
    @classmethod
    def _v_client_op_id(cls, v):
        return _validate_client_op_id_format(v)


def _validate_allowed_worlds_or_error(allowed_worlds: list[str] | None) -> None:
    """`allowed_worlds` の各 world_id を個別に strict resolve する（全 world は列挙しない・空リスト/None は何もしない）。未知の world は 422、resolver（registry/root）到達不可は 503。"""
    if not allowed_worlds:
        return
    for wid in allowed_worlds:
        try:
            res = worlds.resolve_external_world(wid)
        except worlds.ExternalResolverError as e:
            raise HTTPException(
                503, "world の実在を確認できませんでした（一時的な障害の可能性があります）") from e
        if res.status != "ok":
            raise HTTPException(422, f"未知の world が指定されました: {wid}")


def _validate_future_expiry(dt: datetime | None, field_label: str) -> None:
    """API キーの有効期限は未来の日時のみ許可する（過去日は 422）。無期限（None）はそのまま許可。"""
    if dt is not None and dt <= datetime.now(timezone.utc):
        raise HTTPException(422, f"{field_label}は未来の日時で指定してください")


def _validate_webhook_url_or_error(webhook_url: str | None) -> None:
    """`webhook_url`（キー発行時のオプトイン）が宛先ポリシー（admin allowlist・loopback も対象）を満たすか検証する。None（未指定）は許可（Webhook 無効のまま発行）。不許可は 422（`webhooks.assert_webhook_url_allowed` が `WebhookUrlInvalid` を送出）。"""
    if webhook_url is None:
        return
    try:
        webhooks.assert_webhook_url_allowed(webhook_url)
    except webhooks.WebhookUrlInvalid as e:
        raise HTTPException(422, str(e)) from e


_EXT_ADMIN_AUTH_RESPONSES = {
    401: {"description": "ログインが必要です（セッション Cookie）", "headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
    403: {"description": "管理者権限が必要です", "headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
}
_EXT_ADMIN_RESPONSES = {
    **_EXT_ADMIN_AUTH_RESPONSES,
    503: {"description": "world の実在を確認できませんでした（一時的な障害の可能性があります）",
          "headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
}


def _key_created_out(row: dict, plain: str) -> dict:
    """発行直後のレスポンス（プレーンキーを含み、このレスポンスでのみ返す）。admin 発行・利用者自己発行で共通の形。`webhook_secret` もここでのみ平文で返す（`webhook_url` 未指定なら両方 null）。"""
    return {"ok": True, "id": row["id"], "permissions": row["permissions"], "key": plain, "key_prefix": row["key_prefix"],
            "label": row["label"], "created_at": str(row["created_at"]),
            "allowed_worlds": row.get("allowed_worlds"),
            "expires_at": str(row["expires_at"]) if row.get("expires_at") else None,
            "daily_quota": row.get("daily_quota"), "client_op_id": row.get("client_op_id"),
            "webhook_url": row.get("webhook_url"), "webhook_secret": row.get("webhook_secret")}


def _key_list_out(rows: list, call_counts: dict, uid: str, *, admin=False) -> dict:
    """キー一覧のレスポンス（プレーンキーは含めない）。admin 全件一覧・利用者本人一覧で共通の形。
    `client_op_id` は発行操作の相関トークン（秘密ではない・参照用）。`webhook` は Webhook 登録の有無のみ、`webhook_host` は宛先の host:port までで、path/query・`webhook_secret` は返さない。
    """
    cap = store.get_system_settings().get(key_policy.PERMISSIONS) or []
    now = datetime.now(timezone.utc)

    def can_rotate(r):
        return (r["created_by"] == uid and r["owner_uid"] == (None if admin else uid)
                and r["permissions"] is not None and not r["revoked_at"]
                and (not r["expires_at"] or r["expires_at"] > now))

    return {"user_api_keys_permissions": cap,
            "keys": [{"can_rotate": can_rotate(r), **{k: r[k] for k in
                          ("id", "key_prefix", "label", "created_by", "display_name", "revision", "permissions", "revoked_by", "allowed_worlds",
                           "daily_quota", "owner_uid", "client_op_id")},
                      "created_at": str(r["created_at"]),
                      "revoked_at": str(r["revoked_at"]) if r["revoked_at"] else None,
                      "last_used_at": str(r["last_used_at"]) if r["last_used_at"] else None,
                      "expires_at": str(r["expires_at"]) if r.get("expires_at") else None,
                      "call_count": call_counts.get(r["id"], 0),
                      "webhook": bool(r.get("webhook_url")),
                      "webhook_host": webhooks._host_port_for_audit(r["webhook_url"])
                                      if r.get("webhook_url") else None}
                     for r in rows]}


@base.extras_router.post("/ext/v1/admin/keys", tags=["管理者:外部APIキー"],
                    response_model=api_keys.ExtKeyCreatedResponse,
                    responses={200: {"headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
                              409: {"description": "client_op_id が既存キーと重複しています"
                                                    "（同じ操作トークンで二重に発行しようとした）",
                                    "headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
                              422: request_id._validation_error_response(
                                  "allowed_worlds に実在しない world_id が含まれる場合、"
                                  "有効期限が過去日時の場合、client_op_id が UUID 形式でない場合、"
                                  "webhook_url が宛先ポリシー（admin allowlist・"
                                  "loopback 含む）を満たさない場合"),
                              **_EXT_ADMIN_RESPONSES})
def ext_key_create(req: ExtKeyCreateReq, request: Request,
                   x_request_id: str | None = request_id._XRequestIdIn):
    """外部 API キーを発行する（admin のみ）。プレーンキーはこのレスポンスで 1 度だけ返す（DB はハッシュのみ）。
    `allowed_worlds` は実在する world_id のみ許可する（未知の world は 422）。`expires_at` は ISO 8601 文字列（省略/null＝無期限）・`daily_quota` は 1 以上の整数（省略/null＝無制限）。
    """
    del x_request_id
    u = base._require_admin(base._current_user(request))
    pending = audit.start_audit(request, u["uid"], "ext_api.key_created", "api_key")
    # 検証前に積む（`req.label`/`req.allowed_worlds` は正規化済みの値）。422/503 で失敗しても、何を発行しようとしたかが監査に残る。
    pending["detail"].update({"permissions": req.permissions, "label": req.label, "allowed_worlds": req.allowed_worlds,
                              "expires_at": req.expires_at, "daily_quota": req.daily_quota,
                              "webhook": bool(req.webhook_url)})
    _validate_allowed_worlds_or_error(req.allowed_worlds)
    expires_at = base._parse_announcement_dt(req.expires_at, "有効期限")
    _validate_future_expiry(expires_at, "有効期限")
    _validate_webhook_url_or_error(req.webhook_url)
    # secret は登録時に生成し平文保管する（署名生成に平文が必要）。
    webhook_secret = secrets.token_urlsafe(32) if req.webhook_url else None
    plain = auth._generate_key()
    try:
        row = store.insert_api_key(auth._hash_key(plain), plain[:12], req.label, u["uid"],
                                   allowed_worlds=req.allowed_worlds, expires_at=expires_at,
                                   daily_quota=req.daily_quota, client_op_id=req.client_op_id,
                                   permissions=sorted(set(req.permissions)),
                                   webhook_url=req.webhook_url, webhook_secret=webhook_secret)
    except store.ClientOpIdConflictError as e:
        pending["reason"] = "client_op_id_conflict"
        raise HTTPException(409, str(e)) from e
    pending["resource_id"] = str(row["id"])
    pending["detail"].update({"label": row["label"], "key_prefix": row["key_prefix"],
                              "allowed_worlds": row.get("allowed_worlds"),
                              "expires_at": str(row["expires_at"]) if row.get("expires_at") else None,
                              "daily_quota": row.get("daily_quota")})
    return _key_created_out(row, plain)


@base.extras_router.get("/ext/v1/admin/keys", tags=["管理者:外部APIキー"],
                   response_model=api_keys.ExtKeyListResponse,
                   responses={200: {"headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
                             **_EXT_ADMIN_AUTH_RESPONSES})
def ext_key_list(request: Request, x_request_id: str | None = request_id._XRequestIdIn):
    """外部 API キー一覧を返す（プレーンキーは含めない・全件・admin のみ）。
    `call_count` は直近分の呼び出し回数。`owner_uid` が非 null のキーは利用者本人が自己発行したもので、admin はこれも含めて全件を見え、失効もできる。
    """
    del x_request_id
    u = base._require_admin(base._current_user(request))
    pending = audit.start_audit(request, u["uid"], "ext_api.key_listed", "api_key")
    rows = store.list_api_keys()
    pending["detail"]["result_count"] = len(rows)
    call_counts = store.count_ext_api_calls_by_key([r["id"] for r in rows])
    return _key_list_out(rows, call_counts, u["uid"], admin=True)


@base.extras_router.delete("/ext/v1/admin/keys/{key_id}", tags=["管理者:外部APIキー"],
                      response_model=api_keys.ExtKeyRevokeResponse,
                      responses={200: {"headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
                                404: {"description": "キーが見つかりません",
                                      "headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
                                422: request_id._validation_error_response("key_id が整数でない場合"),
                                **_EXT_ADMIN_AUTH_RESPONSES})
def ext_key_revoke(key_id: int, request: Request,
                   x_request_id: str | None = request_id._XRequestIdIn):
    """キーを失効する（soft・冪等）。未知 id は 404。admin は所有者を問わず任意のキー（利用者自己発行を含む）を失効できる。"""
    del x_request_id
    u = base._require_admin(base._current_user(request))
    pending = audit.start_audit(request, u["uid"], "ext_api.key_revoked", "api_key",
                                  resource_id=str(key_id))
    row = store.revoke_api_key(key_id, u["uid"])
    if not row:
        pending["reason"] = "not_found"
        raise HTTPException(404, "キーが見つかりません")
    pending["detail"].update({"key_prefix": row["key_prefix"], "label": row["label"]})
    return {"ok": True, "id": key_id, "revoked_at": str(row["revoked_at"])}


@base.extras_router.post("/ext/v1/admin/keys/recover", tags=["管理者:外部APIキー"],
                    response_model=api_keys.ExtKeyRecoverResponse,
                    responses={200: {"headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
                              422: request_id._validation_error_response(
                                  "client_op_id が UUID 形式でない場合"),
                              **_EXT_ADMIN_AUTH_RESPONSES})
def ext_key_recover(req: ExtKeyRecoverReq, request: Request,
                    x_request_id: str | None = request_id._XRequestIdIn):
    """`POST /ext/v1/admin/keys` の応答が届かなかった（タイムアウト・通信断・不正な形の応答等）場合の回復専用エンドポイント。
    この admin 自身が発行操作を試みた `client_op_id` に一致する未失効キーだけを、単一の原子的な操作で照合・失効する（他人のキーには触れない）。
    `found: false` は「POST がサーバーに届かなかった」か「まだコミットされていない」のいずれか（呼び出し側で有界に再試行する）。
    """
    del x_request_id
    u = base._require_admin(base._current_user(request))
    pending = audit.start_audit(request, u["uid"], "ext_api.key_recover_attempted", "api_key")
    pending["detail"]["client_op_id"] = req.client_op_id
    row = store.revoke_unconfirmed_key_by_client_op_id(
        req.client_op_id, u["uid"], created_by=u["uid"])
    if row is None:
        pending["reason"] = "no_match"
        return {"found": False, "id": None, "revoked_at": None}
    pending["resource_id"] = str(row["id"])
    return {"found": True, "id": row["id"], "revoked_at": str(row["revoked_at"])}


# 利用者本人による API キーの自己発行/一覧/失効/回復（4 ルート）。個人設定ページと同じ Cookie 認証（`_current_user`）で、admin 権限は不要（`_require_admin` を呼ばない）。本人の分だけ見え、本人の分だけ失効・回復できる。

def _enforce_self_world_scope(uid: str, requested: list[str] | None) -> list[str] | None:
    """利用者自己発行キーの world スコープを本人のアクセス範囲の部分集合に強制する。`worlds.accessible_world_ids(uid)` が None（現状＝全ユーザーが全 world にアクセス可）ならそのまま返し、非 None なら未指定は本人の範囲へ絞り、範囲外の world を指定されたら 403。"""
    accessible = worlds.accessible_world_ids(uid)
    if accessible is None:
        return requested
    accessible_set = set(accessible)
    if requested is None:
        return sorted(accessible_set)
    outside = [w for w in requested if w not in accessible_set]
    if outside:
        raise HTTPException(
            403, f"アクセスできない資料フォルダ（world）が指定されています: {', '.join(outside)}")
    return requested


@base.extras_router.post("/ext/v1/keys", tags=["外部連携API"],
                    response_model=api_keys.ExtKeyCreatedResponse,
                    responses={200: {"headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
                              403: {"description": "利用者による API キー発行が許可されていません、"
                                                    "またはアクセスできない world が指定されています",
                                    "headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
                              409: {"description": "client_op_id が既存キーと重複しています"
                                                    "（同じ操作トークンで二重に発行しようとした）",
                                    "headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
                              422: request_id._validation_error_response(
                                  "allowed_worlds に実在しない world_id が含まれる場合、"
                                  "有効期限が過去日時の場合、daily_quota が現在の上限を超える場合、"
                                  "client_op_id が UUID 形式でない場合、webhook_url が宛先ポリシー"
                                  "（admin allowlist・loopback 含む）を満たさない場合"),
                              401: {"description": "ログインが必要です（セッション Cookie）",
                                    "headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)}})
def ext_self_key_create(req: ExtSelfKeyCreateReq, request: Request,
                        x_request_id: str | None = request_id._XRequestIdIn):
    """利用者本人の API キーを発行する（`system_settings.user_api_keys_allowed` が true のときのみ）。
    world スコープは本人のアクセス範囲に絞られる。`daily_quota` の上限チェックと許可トグルの最終判定は、発行の書込み直前にロック内で DB から再読して行う（先に行う事前チェックは早期リターン用）。プレーンキーはこの応答でのみ返す。
    """
    del x_request_id
    u = base._current_user(request)
    auth.require_user_api_keys_allowed()
    pending = audit.start_audit(request, u["uid"], "ext_api.key_created", "api_key")
    pending["detail"].update({"permissions": req.permissions, "label": req.label, "allowed_worlds": req.allowed_worlds,
                              "expires_at": req.expires_at, "daily_quota": req.daily_quota,
                              "self_issued": True, "webhook": bool(req.webhook_url)})
    _validate_allowed_worlds_or_error(req.allowed_worlds)
    allowed_worlds = _enforce_self_world_scope(u["uid"], req.allowed_worlds)
    expires_at = base._parse_announcement_dt(req.expires_at, "有効期限")
    _validate_future_expiry(expires_at, "有効期限")
    _validate_webhook_url_or_error(req.webhook_url)
    webhook_secret = secrets.token_urlsafe(32) if req.webhook_url else None
    plain = auth._generate_key()
    try:
        row = store.insert_api_key(auth._hash_key(plain), plain[:12], req.label, u["uid"],
                                   allowed_worlds=allowed_worlds, expires_at=expires_at,
                                   daily_quota=req.daily_quota, owner_uid=u["uid"],
                                   client_op_id=req.client_op_id,
                                   permissions=sorted(set(req.permissions)),
                                   webhook_url=req.webhook_url, webhook_secret=webhook_secret)
    except store.UserApiKeysDisallowedError as e:
        pending["reason"] = "user_api_keys_disallowed"
        raise HTTPException(403, str(e)) from e
    except store.SelfIssuedQuotaExceededError as e:
        pending["reason"] = "daily_quota_exceeded"
        raise HTTPException(422, str(e)) from e
    except store.ClientOpIdConflictError as e:
        pending["reason"] = "client_op_id_conflict"
        raise HTTPException(409, str(e)) from e
    pending["resource_id"] = str(row["id"])
    pending["detail"].update({"label": row["label"], "key_prefix": row["key_prefix"],
                              "allowed_worlds": row.get("allowed_worlds"),
                              "expires_at": str(row["expires_at"]) if row.get("expires_at") else None,
                              "daily_quota": row.get("daily_quota")})
    return _key_created_out(row, plain)


@base.extras_router.get("/ext/v1/keys", tags=["外部連携API"],
                   response_model=api_keys.ExtKeyListResponse,
                   responses={200: {"headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
                             403: {"description": "利用者による API キー発行が許可されていません",
                                   "headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
                             401: {"description": "ログインが必要です（セッション Cookie）",
                                   "headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)}})
def ext_self_key_list(request: Request, x_request_id: str | None = request_id._XRequestIdIn):
    """本人が発行した API キーの一覧を返す（プレーンキーは含めない・他人のキーは見えない）。機能トグルが OFF のときは一覧そのものを見せない。"""
    del x_request_id
    u = base._current_user(request)
    auth.require_user_api_keys_allowed()
    pending = audit.start_audit(request, u["uid"], "ext_api.key_listed", "api_key")
    rows = store.list_api_keys(owner_uid=u["uid"])
    pending["detail"]["result_count"] = len(rows)
    call_counts = store.count_ext_api_calls_by_key([r["id"] for r in rows])
    return _key_list_out(rows, call_counts, u["uid"])


@base.extras_router.delete("/ext/v1/keys/{key_id}", tags=["外部連携API"],
                      response_model=api_keys.ExtKeyRevokeResponse,
                      responses={200: {"headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
                                403: {"description": "利用者による API キー発行が許可されていません",
                                      "headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
                                404: {"description": "キーが見つかりません",
                                      "headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
                                422: request_id._validation_error_response("key_id が整数でない場合"),
                                401: {"description": "ログインが必要です（セッション Cookie）",
                                      "headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)}})
def ext_self_key_revoke(key_id: int, request: Request,
                        x_request_id: str | None = request_id._XRequestIdIn):
    """本人が発行したキーを失効する（soft・冪等）。他人/admin 発行のキー・未知 id は 404。機能トグルが OFF のときは拒否する。"""
    del x_request_id
    u = base._current_user(request)
    auth.require_user_api_keys_allowed()
    pending = audit.start_audit(request, u["uid"], "ext_api.key_revoked", "api_key",
                                  resource_id=str(key_id))
    row = store.revoke_api_key(key_id, u["uid"], owner_uid=u["uid"])
    if not row:
        pending["reason"] = "not_found"
        raise HTTPException(404, "キーが見つかりません")
    pending["detail"].update({"key_prefix": row["key_prefix"], "label": row["label"]})
    return {"ok": True, "id": key_id, "revoked_at": str(row["revoked_at"])}


@base.extras_router.post("/ext/v1/keys/recover", tags=["外部連携API"],
                    response_model=api_keys.ExtKeyRecoverResponse,
                    responses={200: {"headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
                              403: {"description": "利用者による API キー発行が許可されていません",
                                    "headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)},
                              422: request_id._validation_error_response(
                                  "client_op_id が UUID 形式でない場合"),
                              401: {"description": "ログインが必要です（セッション Cookie）",
                                    "headers": dict(request_id._REQUEST_ID_OPENAPI_HEADER)}})
def ext_self_key_recover(req: ExtKeyRecoverReq, request: Request,
                         x_request_id: str | None = request_id._XRequestIdIn):
    """自己発行の `POST /ext/v1/keys` の応答が届かなかった場合の回復専用エンドポイント（自己発行版・本人のキーだけを照合）。機能トグルが OFF のときは拒否する（OFF になった時点で自己発行キーは一括失効済みのため、実質は常に `found: false`）。"""
    del x_request_id
    u = base._current_user(request)
    auth.require_user_api_keys_allowed()
    pending = audit.start_audit(request, u["uid"], "ext_api.key_recover_attempted", "api_key")
    pending["detail"]["client_op_id"] = req.client_op_id
    row = store.revoke_unconfirmed_key_by_client_op_id(
        req.client_op_id, u["uid"], owner_uid=u["uid"])
    if row is None:
        pending["reason"] = "no_match"
        return {"found": False, "id": None, "revoked_at": None}
    pending["resource_id"] = str(row["id"])
    return {"found": True, "id": row["id"], "revoked_at": str(row["revoked_at"])}
