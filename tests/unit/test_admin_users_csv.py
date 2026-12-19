"""管理画面のユーザー CSV 差分確認。"""
import pytest
from fastapi import HTTPException

from sherpa.routers.admin_users import _csv_preview, _csv_rows, _revision, _selected_rows


def test_preview_preserves_disabled_account_and_rejects_conflicts():
    old = {"uid": "first", "email": "used@example.test", "display_name": "=test", "role": "user", "status": "disabled"}
    raw = ("uid,display_name,email,role,password\n"
           "first,'=test,,user,ignored-test-value\n"
           "other,別人,used@example.test,user,\n"
           "other,重複,,user,\n").encode()
    rows = _csv_preview(_csv_rows(raw, True), [old])
    assert rows[0]["changes"] == {"email": None}
    assert rows[0]["before"]["status"] == "disabled"
    assert "ignored-test-value" not in str(rows)
    assert "メール" in rows[1]["error"]
    assert "重複" in rows[2]["error"]


def test_exported_four_columns_cannot_grant_admin():
    old = {"uid": "first", "email": None, "display_name": "利用者", "role": "user", "status": "active"}
    rows = _csv_preview(_csv_rows(b"uid,display_name,email,role\nfirst,,,admin\n", True), [old])
    assert "役割" in rows[0]["error"]


def test_apply_will_not_include_unchecked_admin_or_existing_account():
    raw = ("uid,display_name,email,role,password\n"
           "first,利用者,,user,\nsecond,新規,,user,Q9w-E3r-A7\nthird,管理者,,admin,Q9w-E3r-B8\n").encode()
    old = {"uid": "first", "email": None, "display_name": "利用者", "role": "user", "status": "active"}
    rows = _csv_preview(_csv_rows(raw, True), [old])
    revision = _revision("operator", raw, rows)
    assert _selected_rows("operator", raw, rows, revision, ["second"]) == {"second"}
    with pytest.raises(HTTPException) as denied:
        _selected_rows("operator", raw, rows, revision, ["first"])
    assert denied.value.status_code == 422
    with pytest.raises(HTTPException) as stale:
        _selected_rows("operator", raw + b"\n", rows, revision, ["second"])
    assert stale.value.status_code == 409


def test_apply_accepts_explicit_profile_changes_and_rejects_stale_preview():
    old = {"uid": "first", "email": "old@example.test", "display_name": "利用者", "role": "admin", "status": "disabled"}
    raw = "uid,display_name,email,role,password\nfirst,変更,,admin,ignored\n".encode()
    parsed = _csv_rows(raw, True)
    rows = _csv_preview(parsed, [old])
    revision = _revision("operator", raw, rows)
    assert rows[0]["changes"] == {"display_name": "変更", "email": None}
    assert _selected_rows("operator", raw, rows, revision, ["first"]) == {"first"}
    current = _csv_preview(parsed, [{**old, "display_name": "別の変更"}])
    with pytest.raises(HTTPException) as stale:
        _selected_rows("operator", raw, current, revision, ["first"])
    assert stale.value.status_code == 409
