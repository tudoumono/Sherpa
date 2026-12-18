"""認証の形（`SHERPA_AUTH_MODE`）の読み分け・起動の確かめ・前段のヘッダーから本人を作る処理（DB を使わない）。"""
from __future__ import annotations

import logging
import secrets
import uuid

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from sherpa import api, auth, deps, front_auth, store
from sherpa.routers import shares
from sherpa.startup import auth_boot

pytestmark = pytest.mark.unit

_ENV_NAMES = ("SHERPA_ENV", "SHERPA_AUTH_MODE", "SHERPA_AUTH_DISABLED", "SHERPA_AUTH_FRONT_SECRET",
              "SHERPA_ADMIN_PASSWORD")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def _set(monkeypatch, env: dict):
    for k, v in env.items():
        monkeypatch.setenv(k, v)


# ── 形の読み分け

@pytest.mark.parametrize("env, disabled, front", [
    ({}, False, False),
    ({"SHERPA_AUTH_DISABLED": "1"}, True, False),
    ({"SHERPA_AUTH_DISABLED": "yes"}, True, False),
    ({"SHERPA_AUTH_MODE": "  "}, False, False),
    ({"SHERPA_AUTH_MODE": "  ", "SHERPA_AUTH_DISABLED": "true"}, True, False),
    ({"SHERPA_AUTH_MODE": "cookie"}, False, False),
    ({"SHERPA_AUTH_MODE": "cookie", "SHERPA_AUTH_DISABLED": "1"}, False, False),
    ({"SHERPA_AUTH_MODE": "disabled"}, True, False),
    ({"SHERPA_AUTH_MODE": " Disabled "}, True, False),
    ({"SHERPA_AUTH_MODE": "front_header"}, False, True),
    ({"SHERPA_AUTH_MODE": " FRONT_HEADER "}, False, True),
    ({"SHERPA_AUTH_MODE": "front_header", "SHERPA_AUTH_DISABLED": "1"}, False, True),
    ({"SHERPA_AUTH_MODE": "bogus"}, False, False),
    ({"SHERPA_AUTH_MODE": "bogus", "SHERPA_AUTH_DISABLED": "1"}, False, False),
    ({"SHERPA_ENV": "production", "SHERPA_AUTH_MODE": "disabled"}, False, False),
    ({"SHERPA_ENV": "prod", "SHERPA_AUTH_DISABLED": "1"}, False, False),
    ({"SHERPA_ENV": "Production", "SHERPA_AUTH_MODE": "front_header"}, False, True),
])
def test_auth_mode_resolution(monkeypatch, env, disabled, front):
    _set(monkeypatch, env)
    assert auth.auth_disabled() is disabled
    assert auth.front_header_mode() is front


# ── 起動の確かめ

def _secret(n: int = 32) -> str:
    return secrets.token_hex(n)[:n]


@pytest.mark.parametrize("env", [
    {"SHERPA_AUTH_MODE": "bogus"},
    {"SHERPA_AUTH_MODE": "front-header"},
    {"SHERPA_AUTH_MODE": "cookie", "SHERPA_AUTH_DISABLED": "1"},
    {"SHERPA_AUTH_MODE": "front_header", "SHERPA_AUTH_DISABLED": "true", "SHERPA_AUTH_FRONT_SECRET": "x" * 32},
    {"SHERPA_AUTH_MODE": "front_header"},
    {"SHERPA_AUTH_MODE": "front_header", "SHERPA_AUTH_FRONT_SECRET": ""},
    {"SHERPA_AUTH_MODE": "front_header", "SHERPA_AUTH_FRONT_SECRET": "    "},
    {"SHERPA_AUTH_MODE": "front_header", "SHERPA_AUTH_FRONT_SECRET": "   " + "k" * 15 + "   "},
    {"SHERPA_ENV": "production", "SHERPA_AUTH_MODE": "front_header", "SHERPA_AUTH_FRONT_SECRET": "k" * 15},
])
def test_check_auth_mode_refuses_startup(monkeypatch, env):
    _set(monkeypatch, env)
    with pytest.raises(RuntimeError) as ei:
        api._check_auth_mode()
    secret = env.get("SHERPA_AUTH_FRONT_SECRET", "").strip()
    if secret:
        assert secret not in str(ei.value)
        assert str(len(secret)) not in str(ei.value)


@pytest.mark.parametrize("env", [
    {},
    {"SHERPA_AUTH_DISABLED": "1"},
    {"SHERPA_AUTH_MODE": "cookie"},
    {"SHERPA_AUTH_MODE": " Cookie "},
    {"SHERPA_AUTH_MODE": "disabled"},
    {"SHERPA_AUTH_MODE": "disabled", "SHERPA_AUTH_DISABLED": "1"},
    {"SHERPA_AUTH_MODE": "cookie", "SHERPA_AUTH_DISABLED": "0"},
    {"SHERPA_AUTH_MODE": "front_header", "SHERPA_AUTH_FRONT_SECRET": "k" * 16},
    {"SHERPA_AUTH_MODE": "FRONT_HEADER", "SHERPA_AUTH_FRONT_SECRET": "  " + "k" * 16 + "  "},
])
def test_check_auth_mode_allows_startup(monkeypatch, env):
    _set(monkeypatch, env)
    api._check_auth_mode()


def test_default_admin_password_check_skipped_in_front_header_mode(monkeypatch):
    _set(monkeypatch, {"SHERPA_ENV": "production", "SHERPA_AUTH_MODE": "front_header"})
    api._warn_default_admin_password()
    monkeypatch.setenv("SHERPA_AUTH_MODE", "cookie")
    with pytest.raises(RuntimeError):
        api._warn_default_admin_password()


@pytest.mark.parametrize("env, logged", [
    ({"SHERPA_ENV": "production", "SHERPA_AUTH_MODE": "disabled"}, True),
    ({"SHERPA_ENV": "dev", "SHERPA_AUTH_MODE": "disabled"}, False),
    ({"SHERPA_ENV": "production", "SHERPA_AUTH_MODE": "front_header"}, False),
    ({"SHERPA_ENV": "production", "SHERPA_AUTH_MODE": "cookie"}, False),
])
def test_warn_auth_disabled_in_production_covers_mode_disabled(monkeypatch, caplog, env, logged):
    _set(monkeypatch, env)
    with caplog.at_level(logging.ERROR, logger="sherpa"):
        api._warn_auth_disabled_in_production()
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == (1 if logged else 0)
    if logged:
        assert "SHERPA_AUTH_MODE=disabled" in errors[0].getMessage()


def test_auth_bootstrap_in_front_header_mode_audits_and_creates_no_admin(monkeypatch):
    secret = _secret()
    _set(monkeypatch, {"SHERPA_AUTH_MODE": "front_header", "SHERPA_AUTH_FRONT_SECRET": secret})
    monkeypatch.setattr(auth_boot, "_auth_startup_audited", False)
    audits = []
    monkeypatch.setattr(store, "audit", lambda *a, **kw: audits.append((a, kw)))

    def _no_user_lookup(*_a, **_kw):
        raise AssertionError("初期管理者を作りに行った")

    monkeypatch.setattr(store, "get_user_by_uid", _no_user_lookup)
    monkeypatch.setattr(store, "upsert_user", _no_user_lookup)
    auth_boot._auth_bootstrap_on_startup()
    assert [a[1] for a, _kw in audits] == ["auth.front_header_mode"]
    assert secret not in repr(audits)
    assert deps._ensure_initial_admin() is None


# ── 前段のヘッダーから本人を作る

def _request(headers: dict, cookies: str | None = None) -> Request:
    raw = []
    for k, v in headers.items():
        raw.append((k.lower().encode("latin-1"), v if isinstance(v, bytes) else v.encode("latin-1")))
    if cookies:
        raw.append((b"cookie", cookies.encode("latin-1")))
    return Request({"type": "http", "method": "GET", "path": "/", "headers": raw, "query_string": b""})


@pytest.fixture
def front(monkeypatch):
    secret = _secret()
    _set(monkeypatch, {"SHERPA_AUTH_MODE": "front_header", "SHERPA_AUTH_FRONT_SECRET": secret})
    ensured: list = []
    monkeypatch.setattr(store, "ensure_passwordless_user", lambda uid: ensured.append(uid))
    monkeypatch.setattr(store, "session_user", lambda *_a: pytest.fail("Cookie のセッションを読んだ"))
    return {"secret": secret, "ensured": ensured}


def _ok_headers(secret: str, **extra) -> dict:
    h = {"authorization": f"Bearer {secret}", "x-slouch-user-id": str(uuid.uuid4()),
         "x-slouch-org-id": str(uuid.uuid4())}
    h.update(extra)
    return h


def _status(req: Request) -> int:
    with pytest.raises(HTTPException) as ei:
        deps._current_user(req)
    return ei.value.status_code


def test_front_user_from_headers(front):
    h = _ok_headers(front["secret"], **{"x-slouch-org-admin": "true"})
    user = deps._current_user(_request(h))
    assert user == {"uid": h["x-slouch-user-id"], "email": None, "display_name": None, "role": "user",
                    "status": "active", "must_change_password": False}
    assert front["ensured"] == [h["x-slouch-user-id"]]


@pytest.mark.parametrize("scheme", ["Bearer", "bearer", "BEARER", "bEaReR"])
def test_bearer_scheme_is_case_insensitive(front, scheme):
    h = _ok_headers(front["secret"])
    h["authorization"] = f"{scheme} {front['secret']}"
    assert deps._current_user(_request(h))["role"] == "user"


@pytest.mark.parametrize("authorization", [
    None,
    "",
    "Bearer",
    "Bearer ",
    "Basic {s}",
    "{s}",
    "Bearer {s}x",
    "Bearer x{s}",
    "Bearer " + "0" * 32,
    "Bearer {s}".encode("latin-1") + "あ".encode(),
    "Bearer ".encode("latin-1") + "秘密の値".encode(),
])
def test_wrong_or_missing_secret_is_401(front, authorization):
    h = _ok_headers(front["secret"])
    if authorization is None:
        del h["authorization"]
    elif isinstance(authorization, bytes):
        h["authorization"] = authorization.replace(b"{s}", front["secret"].encode())
    else:
        h["authorization"] = authorization.format(s=front["secret"])
    assert _status(_request(h)) == 401
    assert front["ensured"] == []


def test_no_configured_secret_is_401(front, monkeypatch):
    h = _ok_headers(front["secret"])
    for value in ("", "   "):
        monkeypatch.setenv("SHERPA_AUTH_FRONT_SECRET", value)
        assert _status(_request(h)) == 401
        h["authorization"] = "Bearer " + value
        assert _status(_request(h)) == 401
    monkeypatch.delenv("SHERPA_AUTH_FRONT_SECRET")
    assert _status(_request(h)) == 401
    assert front["ensured"] == []


@pytest.mark.parametrize("name", ["x-slouch-user-id", "x-slouch-org-id"])
@pytest.mark.parametrize("value", [
    None, "", "admin", "not-a-uuid", "0" * 32, "{" + "0" * 8 + "-0000-0000-0000-" + "0" * 12 + "}",
    "0" * 8 + "-0000-0000-0000-" + "0" * 11 + "g", "0" * 8 + "-0000-0000-0000-" + "0" * 13,
    "0" * 8 + "-0000-0000-0000-" + "0" * 12 + "\n", "ゼロ" * 18,
])
def test_ids_must_be_uuid(front, name, value):
    h = _ok_headers(front["secret"])
    if value is None:
        del h[name]
    else:
        h[name] = value.encode("utf-8")
    assert _status(_request(h)) == 401
    assert front["ensured"] == []


@pytest.mark.parametrize("name", ["authorization", "x-slouch-user-id", "x-slouch-org-id", "x-slouch-org-admin",
                                  "x-slouch-role", "x-slouch-session-id", "x-slouch-run-id",
                                  "x-slouch-access-token"])
@pytest.mark.parametrize("valid_first", [True, False])
def test_duplicated_front_header_is_401(front, name, valid_first):
    """前段のヘッダーが同じ名前で 2 つ届いた要求は、正しい値がどちら側にあっても 401（先頭の値を黙って使わない）。"""
    h = _ok_headers(front["secret"])
    h.setdefault(name, "true" if name == "x-slouch-org-admin" else "value")
    key = name.encode("latin-1")
    good = (key, h[name].encode("latin-1"))
    other = (key, (f"Bearer {_secret()}" if name == "authorization" else str(uuid.uuid4())).encode("latin-1"))
    raw = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in h.items() if k != name]
    raw += [good, other] if valid_first else [other, good]
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": raw, "query_string": b""})
    assert _status(request) == 401
    assert front["ensured"] == []


def test_uppercase_uuid_is_lowercased(front):
    uid = str(uuid.uuid4())
    org = str(uuid.uuid4())
    req = _request(_ok_headers(front["secret"], **{"x-slouch-user-id": uid.upper(), "x-slouch-org-id": org.upper()}))
    assert deps._current_user(req)["uid"] == uid
    assert front["ensured"] == [uid]
    assert req.state.front_context.org_id == org


def test_cookie_alone_is_not_a_user(front):
    assert _status(_request({}, cookies=f"{deps._COOKIE}=some-session-token")) == 401


def test_front_context_on_request_state_hides_access_token(front):
    token = "tok-" + _secret()
    session_id = str(uuid.uuid4())
    run_id = str(uuid.uuid4())
    h = _ok_headers(front["secret"], **{
        "x-slouch-org-admin": "TRUE", "x-slouch-role": "editor", "x-slouch-session-id": session_id,
        "x-slouch-run-id": run_id, "x-slouch-access-token": token})
    req = _request(h)
    user = deps._current_user(req)
    ctx = req.state.front_context
    assert ctx == front_auth.FrontContext(org_id=h["x-slouch-org-id"], org_admin=True, role="editor",
                                          session_id=session_id, run_id=run_id, access_token=token)
    assert token not in repr(ctx) and token not in str(ctx)
    assert token not in repr(user)
    with pytest.raises(AttributeError):
        ctx.org_admin = False


def test_org_admin_false_and_missing(front):
    for value in ("false", "1", "yes", None):
        extra = {} if value is None else {"x-slouch-org-admin": value}
        req = _request(_ok_headers(front["secret"], **extra))
        deps._current_user(req)
        assert req.state.front_context.org_admin is False


def test_logs_on_401_hide_secret_and_token(front, caplog):
    token = "tok-" + _secret()
    wrong = _secret()
    cases = [
        {"authorization": f"Bearer {wrong}", "x-slouch-access-token": token},
        {"authorization": f"Bearer {front['secret']}", "x-slouch-user-id": "bad", "x-slouch-access-token": token},
        {"authorization": f"Bearer {front['secret']}", "x-slouch-user-id": str(uuid.uuid4()),
         "x-slouch-org-id": "bad", "x-slouch-access-token": token},
    ]
    with caplog.at_level(logging.DEBUG):
        for h in cases:
            with pytest.raises(HTTPException) as ei:
                deps._current_user(_request(h))
            assert ei.value.status_code == 401
            for v in (front["secret"], wrong, token):
                assert v not in str(ei.value.detail)
    assert caplog.records
    for v in (front["secret"], wrong, token):
        assert v not in caplog.text


def test_row_failure_is_503_without_details(front, monkeypatch, caplog):
    def _boom(uid):
        raise RuntimeError(f"connection refused for {uid}")

    monkeypatch.setattr(store, "ensure_passwordless_user", _boom)
    h = _ok_headers(front["secret"])
    with caplog.at_level(logging.DEBUG), pytest.raises(HTTPException) as ei:
        deps._current_user(_request(h))
    assert ei.value.status_code == 503
    assert "connection refused" not in str(ei.value.detail)
    assert h["x-slouch-user-id"] not in str(ei.value.detail)
    assert front["secret"] not in caplog.text
    assert h["x-slouch-user-id"] not in caplog.text


def test_share_click_is_404_in_front_header_mode(front, monkeypatch):
    monkeypatch.setattr(store, "resolve_share_by_token", lambda *_a: pytest.fail("共有を引いた"))
    req = _request(_ok_headers(front["secret"]), cookies=f"{deps._COOKIE}=some-session-token")
    with pytest.raises(HTTPException) as ei:
        shares.share_click("some-share-token", req)
    assert ei.value.status_code == 404
