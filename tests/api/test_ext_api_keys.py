"""外部連携 API のキーの範囲・期限・回復。"""
from __future__ import annotations

import uuid
import pytest
from sherpa import store
from test_ext_api import (  # noqa: F401
    _ADMIN_KEYS,
    _SELF_KEYS,
    _TAX_DOC,
    _as_admin,
    _audit_writer_running,
    _capabilities,
    _db,
    _doc,
    _issuer,
    _key,
    _list_row,
    _login,
    _logout,
    _mk_admin,
    _mk_user,
    _search,
    _self_issue_enabled,
    _sfx,
    client,
)

# ===== API キーの world スコープ =====

def test_scoped_key_enforces_world_scope_across_endpoints():
    issued = _key("scoped", allowed_worlds=["v1"])
    key = issued["key"]
    with _as_admin():   # 一覧にも allowed_worlds が出る
        row = next(x for x in client.get(_ADMIN_KEYS).json()["keys"] if x["id"] == issued["id"])
        assert row["allowed_worlds"] == ["v1"]

    assert _search({"world": "v1", "query": "税", "engines": ["keyword"]}, key).status_code == 200
    assert _doc("v1", _TAX_DOC, key).status_code == 200
    for r in (_search({"world": "other-world-xyz", "query": "x"}, key),
              _doc("other-world-xyz", "a.md", key)):
        assert r.status_code == 403, r.text
    r = _capabilities(key)
    assert r.status_code == 200, r.text
    assert {w["world"] for w in r.json()["worlds"]} == {"v1"}


def test_unscoped_key_allows_any_world():
    """既存キー（allowed_worlds=null）は従来どおり全 world にアクセスできる（後方互換）。"""
    issued = _key("unscoped")
    assert issued["allowed_worlds"] is None
    assert _search({"world": "v1", "query": "税", "engines": ["keyword"]}, issued["key"]).status_code == 200
    r = _search({"world": "some-other-world-abc", "query": "x"}, issued["key"])
    assert r.status_code == 404, r.text   # スコープではなく世界不在の 404


def test_key_create_empty_allowed_worlds_denies_all():
    issued = _key("denyall", allowed_worlds=[])
    assert issued["allowed_worlds"] == []
    assert _search({"world": "v1", "query": "x"}, issued["key"]).status_code == 403
    assert _doc("v1", _TAX_DOC, issued["key"]).status_code == 403
    r = _capabilities(issued["key"])
    assert r.status_code == 200, r.text
    assert r.json()["worlds"] == []


@pytest.mark.parametrize("worlds_in", [["not a valid id!"], ["nonexistent-world-zzz"]],
                         ids=["invalid_identifier", "unknown_world"])
def test_key_create_rejects_invalid_or_unknown_world(worlds_in):
    with _as_admin():
        r = client.post(_ADMIN_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"badworld-{_sfx()}", "allowed_worlds": worlds_in})
        assert r.status_code == 422, r.text


def test_key_create_two_world_scope(tmp_path):
    """2 つの実在 world をスコープに持てる（本物の registry 行・resolver はモックしない）。
    スコープに未知の world を含めると発行時点で 422。"""
    second_world = f"v2real{_sfx()}"
    root2 = tmp_path / "root2"
    root2.mkdir()
    (root2 / "note.md").write_text("第二世界の資料です", encoding="utf-8")
    store.upsert_world(second_world, str(root2))
    try:
        issued = _key("twoworld", allowed_worlds=["v1", second_world])
        assert issued["allowed_worlds"] == ["v1", second_world]
        with _as_admin():
            r = client.post(_ADMIN_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"badscope-{_sfx()}",
                                               "allowed_worlds": [second_world, "nonexistent-world-zzz"]})
            assert r.status_code == 422, r.text

        key = issued["key"]
        assert _search({"world": "v1", "query": "税", "engines": ["keyword"]}, key).status_code == 200
        assert _search({"world": second_world, "query": "資料", "engines": ["keyword"]},
                       key).status_code == 200
        r = _doc(second_world, "note.md", key)
        assert r.status_code == 200, r.text
        assert "第二世界" in r.text
    finally:
        # 本物の registry 行は共有テスト DB に残ると `worlds.register()`（全体で 1 本だけ）を使う他テストを壊す。
        store.delete_world_row(second_world)


# ===== expires_at・daily_quota・client_op_id・利用者自己発行 =====

def test_key_create_with_expires_at_and_daily_quota_round_trip():
    with _as_admin():
        r = client.post(_ADMIN_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"exq-{_sfx()}",
                                           "expires_at": "2099-01-01T00:00:00+00:00", "daily_quota": 5})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["expires_at"] is not None
        assert body["daily_quota"] == 5
        row = next(x for x in client.get(_ADMIN_KEYS).json()["keys"] if x["id"] == body["id"])
        assert row["expires_at"] is not None
        assert row["daily_quota"] == 5
        assert row["call_count"] == 0


@pytest.mark.parametrize("who", ["admin", "self"])
def test_key_create_daily_quota_is_strict_int_with_max(who):
    """`daily_quota` は StrictInt: bool・数字文字列・1,000,000 超は 422（DB の CHECK と同じ上限）で、
    上限ちょうどは許可される。自己発行は管理者の許可上限を 1,000,000 へ上げた上で確認する。"""
    bad = ([0] if who == "admin" else []) + [True, "10", 1_000_001]
    with _issuer(who, user_api_keys_daily_quota_default=1_000_000) as route:
        for v in bad:
            r = client.post(route, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"badq-{_sfx()}", "daily_quota": v})
            assert r.status_code == 422, (v, r.text)
        r = client.post(route, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"maxq-{_sfx()}", "daily_quota": 1_000_000})
        assert r.status_code == 200, r.text
        assert r.json()["daily_quota"] == 1_000_000


@pytest.mark.parametrize("who", ["admin", "self"])
def test_key_create_rejects_past_expiry(who):
    with _issuer(who) as route:
        r = client.post(route, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"pastexp-{_sfx()}", "expires_at": "2000-01-01T00:00:00+00:00"})
        assert r.status_code == 422, r.text


@pytest.mark.parametrize("who", ["admin", "self"])
def test_key_create_client_op_id_round_trips_to_list_and_create_response(who):
    with _issuer(who) as route:
        op_id = str(uuid.uuid4())
        r = client.post(route, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"opid-{_sfx()}", "client_op_id": op_id})
        assert r.status_code == 200, r.text
        assert r.json()["client_op_id"] == op_id
        row = next(x for x in client.get(route).json()["keys"] if x["id"] == r.json()["id"])
        assert row["client_op_id"] == op_id


@pytest.mark.parametrize("who, bad_values", [
    ("admin", ["not-a-uuid", "op-abc123", "12345678-1234-1234-1234", ""]),
    ("self", ["xyz"]),
])
def test_key_create_client_op_id_rejects_non_uuid_format(who, bad_values):
    with _issuer(who) as route:
        for bad in bad_values:
            r = client.post(route, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"badcop-{_sfx()}", "client_op_id": bad})
            assert r.status_code == 422, (bad, r.text)


@pytest.mark.parametrize("who", ["admin", "self"])
def test_key_create_client_op_id_conflict_returns_409(who):
    with _issuer(who) as route:
        op_id = str(uuid.uuid4())
        assert client.post(route, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"dup1-{_sfx()}", "client_op_id": op_id}).status_code == 200
        r = client.post(route, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"dup2-{_sfx()}", "client_op_id": op_id})
        assert r.status_code == 409, r.text


def test_key_create_client_op_id_normalizes_case_and_conflicts_even_after_revoke():
    """大文字で送っても応答は正準小文字形。別の大小文字表記の同じ UUID は 409（大小文字迂回を防ぐ）で、
    失効済みキーの client_op_id でも一意制約は有効。"""
    with _as_admin():
        op_lower = str(uuid.uuid4())
        r1 = client.post(_ADMIN_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"upnorm-{_sfx()}", "client_op_id": op_lower.upper()})
        assert r1.status_code == 200, r1.text
        assert r1.json()["client_op_id"] == op_lower

        r2 = client.post(_ADMIN_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"upnorm2-{_sfx()}", "client_op_id": op_lower})
        assert r2.status_code == 409, r2.text

        assert client.delete(f"{_ADMIN_KEYS}/{r1.json()['id']}").status_code == 200
        r3 = client.post(_ADMIN_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"revdup-{_sfx()}", "client_op_id": op_lower})
        assert r3.status_code == 409, r3.text


def test_key_recover_matches_directly_seeded_uppercase_legacy_row_via_lowercase_query():
    """正規化を経由せず大文字のまま保存された旧行でも、回復 API へ小文字で照会すれば一致する。"""
    with _as_admin() as adm_uid:
        op_id_upper = str(uuid.uuid4()).upper()
        sfx = _sfx()
        with store._connect() as c:
            key_id = c.execute(
                "INSERT INTO api_keys (key_hash, key_prefix, label, created_by, client_op_id) "
                "VALUES (%s,%s,%s,%s,%s) RETURNING id",
                (f"hash-legacyup-{sfx}", f"pfxlgu{sfx}"[:12], "legacy", adm_uid, op_id_upper),
            ).fetchone()["id"]
        rec = client.post(f"{_ADMIN_KEYS}/recover", json={"client_op_id": op_id_upper.lower()})
        assert rec.status_code == 200, rec.text
        assert rec.json()["found"] is True
        assert rec.json()["id"] == key_id


def _recover(route, op_id):
    r = client.post(f"{route}/recover", json={"client_op_id": op_id})
    assert r.status_code == 200, r.text
    return r.json()


def test_key_recover_scoped_to_self_actor_does_not_reach_other_owners_key():
    """回復は認証主体自身が発行操作した行にしか一致しない。B が A の client_op_id で試みても
    A のキーは無傷（別所有者衝突の反転テスト）。"""
    op_id = str(uuid.uuid4())
    sfx = _sfx()
    with _self_issue_enabled():
        uid_a, pw_a = _mk_user(f"{sfx}a")
        _login(uid_a, pw_a)
        created = client.post(_SELF_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"recA-{sfx}", "client_op_id": op_id})
        assert created.status_code == 200, created.text
        key_id = created.json()["id"]
        _logout()

        _login(*_mk_user(f"{sfx}b"))
        assert _recover(_SELF_KEYS, op_id)["found"] is False
        _logout()

        _login(uid_a, pw_a)
        assert _list_row(_SELF_KEYS, key_id)["revoked_at"] is None   # A のキーは無傷
        rec_a = _recover(_SELF_KEYS, op_id)
        assert rec_a["found"] is True
        assert rec_a["id"] == key_id
        _logout()


def test_key_recover_admin_self_success_and_different_admin_denied():
    """admin 自身の回復は成功し、別の admin が同じ client_op_id で試みても見つからない（`created_by` で厳密に絞る）。"""
    sfx = _sfx()
    adm1 = _mk_admin(f"{sfx}1")
    adm2 = _mk_admin(f"{sfx}2")
    op_id = str(uuid.uuid4())

    _login(*adm1)
    created = client.post(_ADMIN_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"rec1-{sfx}", "client_op_id": op_id})
    assert created.status_code == 200, created.text
    key_id = created.json()["id"]
    _logout()

    _login(*adm2)
    assert _recover(_ADMIN_KEYS, op_id)["found"] is False
    _logout()

    _login(*adm1)
    assert _list_row(_ADMIN_KEYS, key_id)["revoked_at"] is None   # 別 admin の回復では無傷
    rec_self = _recover(_ADMIN_KEYS, op_id)
    assert rec_self["found"] is True
    assert rec_self["id"] == key_id
    _logout()


def test_key_recover_admin_and_self_rows_do_not_cross_match():
    """admin 回復は自己発行キー（owner_uid 非 NULL）に、自己発行の回復は admin 発行キーに一致しない
    （client_op_id はグローバル一意のため別々の値で、行の種別が交差しないことを見る）。"""
    admin_op_id, self_op_id = str(uuid.uuid4()), str(uuid.uuid4())
    sfx = _sfx()
    with _self_issue_enabled() as adm:
        _login(adm.uid, adm.pw)
        created_admin = client.post(_ADMIN_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"crossA-{sfx}", "client_op_id": admin_op_id})
        assert created_admin.status_code == 200, created_admin.text
        _logout()

        _login(*_mk_user(sfx))
        created_self = client.post(_SELF_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"crossB-{sfx}", "client_op_id": self_op_id})
        assert created_self.status_code == 200, created_self.text
        assert _recover(_SELF_KEYS, admin_op_id)["found"] is False
        _logout()

        _login(adm.uid, adm.pw)
        assert _recover(_ADMIN_KEYS, self_op_id)["found"] is False
        assert _list_row(_ADMIN_KEYS, created_admin.json()["id"])["revoked_at"] is None
        assert _list_row(_ADMIN_KEYS, created_self.json()["id"])["revoked_at"] is None
        _logout()


def test_key_recover_creates_audit_row():
    """回復の試行は監査ログに残る（`ext_api.key_recover_attempted`・resource_id は失効したキーの id）。"""
    with _as_admin() as adm_uid:
        op_id = str(uuid.uuid4())
        created = client.post(_ADMIN_KEYS, json={"permissions": ["convert", "search", "doc", "codex"], "label": f"audrec-{_sfx()}", "client_op_id": op_id})
        assert created.status_code == 200, created.text
        assert _recover(_ADMIN_KEYS, op_id)["found"] is True

    rows = store.list_audit(actor=adm_uid, action="ext_api.key_recover_attempted", limit=10)
    assert [r for r in rows if r["resource_id"] == str(created.json()["id"])], f"回復の監査行が無い: {rows}"


def test_check_constraint_rejects_out_of_range_daily_quota_at_db_level():
    """アプリ層のバリデーションを迂回した直接 SQL でも、DB の CHECK 制約が範囲外の daily_quota を拒否する。"""
    sfx = _sfx()
    with store._connect() as c:
        with pytest.raises(Exception) as exc_info:
            c.execute(
                "INSERT INTO api_keys (key_hash, key_prefix, label, created_by, daily_quota) "
                "VALUES (%s,%s,%s,%s,%s)",
                (f"hash-chk-{sfx}", f"pfxchk{sfx}"[:12], f"chk-{sfx}", "admin", 2_000_000))
    assert ("api_keys_daily_quota_range" in str(exc_info.value)
            or "check constraint" in str(exc_info.value).lower())
