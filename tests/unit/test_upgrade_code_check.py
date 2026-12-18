"""移行の道具の `code`（M4・T5 の DB の要らない部分）: 許可の一覧に無い削除の文・利用明細の削除・区分の無い表を見つける。
表の区分の一覧（`sherpa.store.table_classes`）は別に作っている。ここでは同じ形（表の名前 → keep/rebuildable/transient）の写しを使う。
"""
from __future__ import annotations

import os

from scripts.upgrade_parts import cli, code_check, common
from sherpa.store import destructive_ddl

SCHEMA = [
    "CREATE TABLE IF NOT EXISTS users (uid TEXT PRIMARY KEY)",
    "CREATE TABLE IF NOT EXISTS ocr_jobs (id BIGSERIAL PRIMARY KEY)",
    "DROP TABLE ocr_jobs",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS gemini_api_key",
]
CLASSES = {"users": "keep", "ocr_jobs": "rebuildable"}
ALLOWED = (("DROP TABLE ocr_jobs", "作り直せる", "0.20.0"),
           ("ALTER TABLE user_settings DROP COLUMN IF EXISTS gemini_api_key", "使わなくなった認証情報", "0.20.0"))


def _check(schema, classes, monkeypatch, allowed=ALLOWED):
    monkeypatch.setattr(destructive_ddl, "ALLOWED", allowed)
    rep = common.Report()
    code_check.check(rep, schema, classes)
    return rep


def test_allowed_schema_passes(monkeypatch):
    assert not _check(SCHEMA, CLASSES, monkeypatch).failed()


def test_unlisted_delete_fails(monkeypatch):
    rep = _check([*SCHEMA, "DELETE FROM users WHERE uid = 'x'"], CLASSES, monkeypatch)
    assert rep.failed()
    assert any(ln[0] == "C-1" and ln[1] == common.NG for ln in rep.lines)


def test_usage_delete_fails_even_if_listed(monkeypatch):
    stmt = "DELETE FROM usage_events WHERE kind = 'intent'"
    rep = _check([*SCHEMA, stmt], CLASSES, monkeypatch, allowed=(*ALLOWED, (stmt, "理由", "0.20.0")))
    assert next(ln for ln in rep.lines if ln[0] == "C-2")[1] == common.NG


def test_table_without_class_fails(monkeypatch):
    rep = _check([*SCHEMA, "CREATE TABLE IF NOT EXISTS brand_new (id INT)"], CLASSES, monkeypatch)
    assert next(ln for ln in rep.lines if ln[0] == "C-3")[1] == common.NG


def test_unknown_class_and_missing_list_fail(monkeypatch):
    assert _check(SCHEMA, {**CLASSES, "users": "forever"}, monkeypatch).failed()
    assert _check(SCHEMA, None, monkeypatch).failed()


def test_code_command_exit_codes(monkeypatch):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(common, "connect", lambda **k: (_ for _ in ()).throw(AssertionError("DB につないだ")))
    monkeypatch.setattr(code_check, "load_classes", lambda: dict(CLASSES))
    monkeypatch.setattr(destructive_ddl, "startup_ddl", lambda: list(SCHEMA))
    monkeypatch.setattr(destructive_ddl, "ALLOWED", ALLOWED)
    assert cli.main(["code"]) == common.EXIT_OK
    monkeypatch.setattr(destructive_ddl, "startup_ddl", lambda: [*SCHEMA, "TRUNCATE usage_events"])
    assert cli.main(["code"]) == common.EXIT_NG


def test_code_needs_no_env_file_even_where_a_service_env_exists(monkeypatch, tmp_path):
    (tmp_path / "sys.env").write_text("", encoding="utf-8")
    monkeypatch.setattr(common, "SYSTEM_ENV_FILE", tmp_path / "sys.env")
    monkeypatch.delenv("SHERPA_ENV_FILE", raising=False)
    monkeypatch.setattr(code_check, "load_classes", lambda: dict(CLASSES))
    monkeypatch.setattr(destructive_ddl, "startup_ddl", lambda: list(SCHEMA))
    monkeypatch.setattr(destructive_ddl, "ALLOWED", ALLOWED)
    assert cli.main(["code"]) == common.EXIT_OK
