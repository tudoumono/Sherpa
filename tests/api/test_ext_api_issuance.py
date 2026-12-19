"""外部連携 API のキーの自己発行と発行時の監査。"""
from __future__ import annotations

import json
import uuid
from sherpa import store
from test_ext_api import (  # noqa: F401
    _ADMIN_KEYS,
    _SELF_KEYS,
    _as_admin,
    _audit_one,
    _audit_rows,
    _audit_writer_running,
    _convert,
    _db,
    _disable_keys,
    _h,
    _list_row,
    _login,
    _logout,
    _make_docx_bytes,
    _mk_user,
    _raise,
    _self_issue_enabled,
    _sfx,
    client,
)

def test_self_key_forbidden_when_disabled():
    """既定 OFF では利用者は自己発行できず、一覧・失効・回復も同じゲートで 403。"""
    _login(*_mk_user(_sfx()))
    try:
        assert client.post(_SELF_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"self-{_sfx()}"}).status_code == 403
        assert client.get(_SELF_KEYS).status_code == 403
        assert client.delete(f"{_SELF_KEYS}/999999999").status_code == 403
        assert client.post(f"{_SELF_KEYS}/recover", json={"client_op_id": str(uuid.uuid4())}).status_code == 403
    finally:
        _logout()


def test_self_key_create_list_revoke_when_enabled():
    """許可時は自己発行→一覧→本人失効ができ、他人からは見えない・失効もできない（IDOR 無し）。"""
    sfx = _sfx()
    with _self_issue_enabled() as adm:
        uid, pw = _mk_user(sfx)
        other_uid, other_pw = _mk_user(f"o{sfx}")

        _login(uid, pw)
        r = client.post(_SELF_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"self-{sfx}"})
        assert r.status_code == 200, r.text
        created = r.json()
        assert created["key"].startswith("sk-ext-")
        listed = client.get(_SELF_KEYS).json()["keys"]
        assert {row["id"] for row in listed} == {created["id"]}
        assert listed[0]["allowed_worlds"] is None   # 現状「全員全 world」
        _logout()

        _login(other_uid, other_pw)
        assert client.get(_SELF_KEYS).json()["keys"] == []
        assert client.delete(f"{_SELF_KEYS}/{created['id']}").status_code == 404   # 所有権の有無を外に出さない
        _logout()

        _login(uid, pw)
        r = client.delete(f"{_SELF_KEYS}/{created['id']}")
        assert r.status_code == 200, r.text
        assert r.json()["revoked_at"] is not None
        _logout()

        _login(adm.uid, adm.pw)   # admin は利用者発行分も見える
        assert _list_row(_ADMIN_KEYS, created["id"])["owner_uid"] == uid
        _logout()


def test_self_key_create_daily_quota_is_admin_controlled():
    """自己発行キーの daily_quota は管理者統制: 未指定は既定を適用（空欄で無制限にならない）・上限超過は 422。"""
    with _self_issue_enabled(user_api_keys_daily_quota_default=5) as adm:
        assert adm.put.json()["ext_keys"]["daily_quota_default"]["effective"] == 5
        _login(*_mk_user(_sfx()))
        r = client.post(_SELF_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"quotadef-{_sfx()}"})
        assert r.status_code == 200, r.text
        assert r.json()["daily_quota"] == 5

        r = client.post(_SELF_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"quotaok-{_sfx()}", "daily_quota": 3})
        assert r.status_code == 200, r.text
        assert r.json()["daily_quota"] == 3

        r = client.post(_SELF_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"quotaover-{_sfx()}", "daily_quota": 6})
        assert r.status_code == 422, r.text
        _logout()


def test_self_key_create_daily_quota_fallback_default_when_admin_unset():
    """管理者が既定/上限を設定していなくても組み込みのフォールバック既定が適用される。"""
    with _self_issue_enabled():
        _login(*_mk_user(_sfx()))
        r = client.post(_SELF_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"quotafallback-{_sfx()}"})
        assert r.status_code == 200, r.text
        assert r.json()["daily_quota"] == store.SELF_ISSUED_DAILY_QUOTA_DEFAULT_FALLBACK
        _logout()


def test_self_issued_key_audit_detail_has_owner_uid_on_success_401_429_and_fallback():
    """自己発行キーの `detail.owner_uid` が、行を特定できる全ての監査経路（成功・429・所有者無効の 401・
    フォールバック）で付与される（actor は `ext:{key_id}` のまま）。"""
    sfx = _sfx()
    uid, pw = _mk_user(sfx)
    with _self_issue_enabled():
        try:
            _login(uid, pw)
            r = client.post(_SELF_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"ownaudit-{sfx}", "daily_quota": 1})
            assert r.status_code == 200, r.text
            key, key_id = r.json()["key"], r.json()["id"]
            _logout()

            assert _convert("a.docx", _make_docx_bytes(), key).status_code == 200
            assert _convert("a.docx", _make_docx_bytes(), key).status_code == 429   # daily_quota=1 を使い切り
            store.upsert_user(uid, role="user", status="disabled")
            assert _convert("a.docx", _make_docx_bytes(), key).status_code == 401   # 所有者無効
            store.upsert_user(uid, role="user", status="active")
            # require_api_key 自体が実行されない終了経路（malformed body）。
            r = client.post("/ext/v1/search", content=b"{not valid json",
                            headers={**_h(key, f"probe-ownaudit-fallback-{sfx}"),
                                     "Content-Type": "application/json"})
            assert r.status_code == 422, r.text

            with store._connect() as c:
                rows = c.execute(
                    "SELECT outcome, reason, detail FROM audit_log WHERE actor_user_id=%s ORDER BY id ASC",
                    (f"ext:{key_id}",)).fetchall()
            for label, match in (("success", lambda r: r["outcome"] == "success"),
                                 ("daily_quota_exceeded", lambda r: r["reason"] == "daily_quota_exceeded"),
                                 ("owner_inactive", lambda r: r["reason"] == "owner_inactive"),
                                 ("request_incomplete", lambda r: r["reason"] == "request_incomplete")):
                row = next((r for r in rows if match(r)), None)
                assert row is not None, f"{label} の監査行が見つからない: {rows}"
                assert row["detail"].get("owner_uid") == uid, label
        finally:
            store.upsert_user(uid, role="user", status="active")


def test_self_key_create_disallowed_after_toggle_off_revokes_existing():
    """OFF に戻すと利用者発行キーは一括失効し、以後の認証でも締め出される（PUT /admin/settings の一括失効＋
    `_verify_key_sync` の二重チェック）。"""
    with _self_issue_enabled() as adm:
        _login(*_mk_user(_sfx()))
        r = client.post(_SELF_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"toggle-{_sfx()}"})
        assert r.status_code == 200, r.text
        key = r.json()["key"]
        _logout()
        assert _convert("a.docx", _make_docx_bytes(), key).status_code == 200

        _login(adm.uid, adm.pw)
        r = _disable_keys({"user_api_keys_allowed": False})
        assert r.status_code == 200, r.text
        assert r.json()["ext_keys"]["user_api_keys_allowed"] is False
        _logout()
        assert _convert("a.docx", _make_docx_bytes(), key).status_code == 401


# ===== キー発行の監査（失敗・未処理例外・malformed body） =====

def test_key_create_failure_audits_requested_label_and_allowed_worlds():
    """発行が 422（未知の world）で失敗しても、監査行には検証前の入力（label/allowed_worlds）が残る。"""
    rid = f"probe-keycreate-fail-{_sfx()}"
    label = f"failaudit-{_sfx()}"
    with _as_admin():
        r = client.post(_ADMIN_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": label, "allowed_worlds": ["nonexistent-world-zzz"]},
                        headers=_h(rid=rid))
        assert r.status_code == 422, r.text

    row = _audit_one(rid)
    assert row["detail"]["label"] == label
    assert row["detail"]["allowed_worlds"] == ["nonexistent-world-zzz"]
    assert row["detail"]["http_status"] == 422
    assert row["outcome"] == "error"
    assert row["reason"] == "validation_error"


def test_key_create_unhandled_exception_audits_status_outcome_reason(monkeypatch):
    """検証通過後の未処理例外で 500 になっても `ExtRequestMiddleware` が 500 を組み立てて監査する。
    500 は `_HTTP_OUTCOME_REASON` に無いため reason は既定の "error"。"""
    monkeypatch.setattr(store, "insert_api_key", _raise(RuntimeError("simulated db outage during key insert")))
    rid = f"probe-keycreate-500-{_sfx()}"
    with _as_admin():
        r = client.post(_ADMIN_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"boom500-{_sfx()}", "allowed_worlds": ["v1"]},
                        headers=_h(rid=rid))
        assert r.status_code == 500, r.text
        assert r.headers["X-Request-Id"] == rid

    row = _audit_one(rid)
    assert row["detail"]["http_status"] == 500
    assert row["outcome"] == "error"
    assert row["reason"] == "error"


def test_key_create_malformed_json_body_returns_clean_422_without_stray_audit_row():
    """admin ルート（Cookie 認証）の malformed JSON は `start_audit()` 前に失敗し、フォールバック監査
    （X-API-Key の 5 ルート限定）の対象外＝X-Request-Id 付きの綺麗な 422 で、迷子の監査行を残さない。"""
    rid = f"probe-keycreate-malformed-{_sfx()}"
    with _as_admin():
        r = client.post(_ADMIN_KEYS, content=b"{not valid json at all",
                        headers={"Content-Type": "application/json", "X-Request-Id": rid})
        assert r.status_code == 422, r.text
        assert r.headers["X-Request-Id"] == rid
    assert _audit_rows(rid, "id") == []


def test_admin_key_routes_are_audited():
    """管理系 3 ルート（発行/一覧/失効）も同じ request-level 監査へ統合され、プレーンキーは detail に出ない。"""
    sfx = _sfx()
    rid_create, rid_list, rid_revoke = (f"probe-admin-create-{sfx}", f"probe-admin-list-{sfx}",
                                        f"probe-admin-revoke-{sfx}")
    with _as_admin() as adm_uid:
        r = client.post(_ADMIN_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"adminaudit-{sfx}"}, headers=_h(rid=rid_create))
        assert r.status_code == 200, r.text
        key_id, plain_key = r.json()["id"], r.json()["key"]
        assert client.get(_ADMIN_KEYS, headers=_h(rid=rid_list)).status_code == 200
        r = client.delete(f"{_ADMIN_KEYS}/{key_id}", headers=_h(rid=rid_revoke))
        assert r.status_code == 200, r.text

    with store._connect() as c:
        rows = {row["request_id"]: row for row in c.execute(
            "SELECT request_id, action, actor_user_id, detail FROM audit_log WHERE request_id = ANY(%s)",
            ([rid_create, rid_list, rid_revoke],)).fetchall()}
    assert set(rows) == {rid_create, rid_list, rid_revoke}
    assert rows[rid_create]["action"] == "ext_api.key_created"
    assert rows[rid_create]["actor_user_id"] == adm_uid
    assert rows[rid_list]["action"] == "ext_api.key_listed"
    assert rows[rid_revoke]["action"] == "ext_api.key_revoked"
    for rid, row in rows.items():
        assert plain_key not in json.dumps(row["detail"]), (
            f"監査行 {rid}（{row['action']}）の detail にプレーンキー本体が含まれている: {row['detail']}")
