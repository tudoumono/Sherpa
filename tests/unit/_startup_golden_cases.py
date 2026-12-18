"""起動時の処理の出力の固定のケース（認証の起動・起動時の検査）。名前は架空のものだけ。"""
from __future__ import annotations

SETTINGS_SQL = "SELECT key, value FROM system_settings"
USER_BY_UID_SQL = "must_change_password, password_hash FROM users"


def settings(values: dict) -> list:
    return [SETTINGS_SQL, [{"key": k, "value": v} for k, v in values.items()]]


def _fn(name: str, *args, **kw) -> dict:
    return {"fn": name, "args": list(args), "kw": kw}


_ADMIN_ROW = {"uid": "admin", "email": "admin@example.test", "display_name": "Administrator", "role": "admin",
              "status": "active", "must_change_password": True}

CASES: dict[str, dict] = {
    # ── 認証の起動
    "auth_bootstrap_already_done": {"audited": True, "calls": [_fn("_auth_bootstrap_on_startup")]},
    "auth_bootstrap_disabled_mode": {"env": {"SHERPA_AUTH_DISABLED": "1"},
                                     "calls": [_fn("_auth_bootstrap_on_startup"), _fn("_auth_bootstrap_on_startup")]},
    "auth_bootstrap_disabled_db_down": {"env": {"SHERPA_AUTH_DISABLED": "yes"}, "db": "down",
                                        "calls": [_fn("_auth_bootstrap_on_startup")]},
    "auth_bootstrap_creates_admin": {
        "env": {"SHERPA_ADMIN_PASSWORD": "fake-initial-pw"}, "tree": True,
        "db": [[USER_BY_UID_SQL, {"seq": [[], [dict(_ADMIN_ROW, password_hash="h")]]}],
               ["INSERT INTO users", [_ADMIN_ROW]]],
        "calls": [_fn("_auth_bootstrap_on_startup")]},
    "auth_bootstrap_admin_exists": {
        "db": [[USER_BY_UID_SQL, [dict(_ADMIN_ROW, password_hash="pbkdf2_sha256$1$aa$bb")]]],
        "calls": [_fn("_auth_bootstrap_on_startup")]},
    "auth_bootstrap_admin_db_down": {"db": "down", "calls": [_fn("_auth_bootstrap_on_startup")]},
    "auth_bootstrap_prod_ignores_disabled": {
        "env": {"SHERPA_ENV": "production", "SHERPA_AUTH_DISABLED": "1"},
        "db": [[USER_BY_UID_SQL, [dict(_ADMIN_ROW, password_hash="x")]]],
        "calls": [_fn("_auth_bootstrap_on_startup")]},
    # ── 個人キーの一括削除
    "purge_keys_allowed": {"db": [settings({"personal_api_keys_allowed": True})],
                           "calls": [_fn("_purge_personal_keys_if_disabled_on_startup")]},
    "purge_keys_removed": {"db": [settings({}), ["UPDATE user_settings SET openai_api_key=NULL",
                                                 [{"user_id": "u-alpha"}, {"user_id": "u-beta"}]]],
                           "calls": [_fn("_purge_personal_keys_if_disabled_on_startup")]},
    "purge_keys_nothing": {"db": [settings({"personal_api_keys_allowed": False})],
                           "calls": [_fn("_purge_personal_keys_if_disabled_on_startup")]},
    "purge_keys_db_down": {"db": "down", "calls": [_fn("_purge_personal_keys_if_disabled_on_startup")]},
    "purge_keys_update_fails": {"db": [settings({}), ["UPDATE user_settings", {"raise": "op"}]],
                                "calls": [_fn("_purge_personal_keys_if_disabled_on_startup")]},
    # ── fixtures への到達
    "under_fixtures_values": {
        "dirs": ["fixtures/corpus/w1", "plain/w2"], "symlinks": {"alias": "$BASE/fixtures/corpus"},
        "calls": [_fn("_under_fixtures", ""), _fn("_under_fixtures", None), _fn("_under_fixtures", {"$path": "plain/w2"}),
                  _fn("_under_fixtures", {"$path": "fixtures/corpus/w1"}), _fn("_under_fixtures", {"$path": "alias"}),
                  _fn("_under_fixtures", 12345), _fn("_under_fixtures", "relative/fixtures-like")]},
    "under_fixtures_cwd": {"dirs": ["fixtures/corpus/w1"], "cwd": "fixtures/corpus/w1",
                           "calls": [_fn("_under_fixtures", ""), _fn("_under_fixtures", "."), _fn("_under_fixtures", None)]},
    "warn_fixtures_none": {"db": [["FROM worlds WHERE kb_id", [{"world_id": "w-plain", "root_path": "/srv/plain"}]]],
                           "calls": [_fn("_warn_fixtures")]},
    "warn_fixtures_dev_all_reasons": {
        "dirs": ["fixtures/corpus/w1"],
        "env": {"SHERPA_USE_FIXTURES": "true", "SHERPA_KB_DIR": "$BASE/fixtures/corpus",
                "SHERPA_DERIVED_DIR": "$BASE/fixtures/derived"},
        "db": [["FROM worlds WHERE kb_id", [{"world_id": "w-fx", "root_path": "$BASE/fixtures/corpus/w1"}, {"world_id": "w-plain",
                                                                                         "root_path": "/srv/plain"}]]],
        "calls": [_fn("_warn_fixtures")]},
    "warn_fixtures_world_root_only": {
        "env": {"SHERPA_ENV": "Dev"},
        "db": [["FROM worlds WHERE kb_id", [{"world_id": "w-fx", "root_path": "/opt/x/fixtures/corpus"}]]],
        "calls": [_fn("_warn_fixtures")]},
    "warn_fixtures_prod_refuses": {"env": {"SHERPA_ENV": " PRODUCTION ", "SHERPA_USE_FIXTURES": "1"}, "db": "down",
                                   "calls": [_fn("_warn_fixtures")]},
    "warn_fixtures_prod_short": {"env": {"SHERPA_ENV": "prod", "SHERPA_KB_DIR": "/opt/fixtures/kb"}, "db": "down",
                                 "calls": [_fn("_warn_fixtures")]},
    "warn_fixtures_db_down_quiet": {"env": {"SHERPA_USE_FIXTURES": "no"}, "db": "down",
                                    "calls": [_fn("_warn_fixtures")]},
    # ── テスト用 DB 分離の印
    "warn_test_db_isolated_unset": {"calls": [_fn("_warn_test_db_isolated")]},
    "warn_test_db_isolated_dev": {"env": {"SHERPA_TEST_DB_ISOLATED": "1"}, "calls": [_fn("_warn_test_db_isolated")]},
    "warn_test_db_isolated_prod": {"env": {"SHERPA_TEST_DB_ISOLATED": "1", "SHERPA_ENV": "prod"},
                                   "calls": [_fn("_warn_test_db_isolated")]},
    # ── Codex sandbox
    "warn_codex_sandbox_on": {"calls": [_fn("_warn_codex_sandbox_disabled")]},
    "warn_codex_sandbox_off_dev": {"env": {"SHERPA_CODEX_SANDBOX": "off"}, "calls": [_fn("_warn_codex_sandbox_disabled")]},
    "warn_codex_sandbox_off_prod": {"env": {"SHERPA_CODEX_SANDBOX": "0", "SHERPA_ENV": "production"},
                                    "calls": [_fn("_warn_codex_sandbox_disabled")]},
    # ── 初期 admin パスワード
    "warn_admin_password_set": {"env": {"SHERPA_ENV": "production", "SHERPA_ADMIN_PASSWORD": "fake-pw"},
                                "calls": [_fn("_warn_default_admin_password")]},
    "warn_admin_password_blank_dev": {"env": {"SHERPA_ADMIN_PASSWORD": "   "}, "calls": [_fn("_warn_default_admin_password")]},
    "warn_admin_password_unset_prod": {"env": {"SHERPA_ENV": "prod"}, "calls": [_fn("_warn_default_admin_password")]},
    # ── CHANGE_ME
    "warn_change_me_none": {"env": {"SHERPA_FAKE_A": "ok", "SHERPA_FAKE_B": ""}, "calls": [_fn("_warn_change_me_placeholders")]},
    "warn_change_me_dev": {"env": {"SHERPA_FAKE_ZETA": "x-CHANGE_ME-y", "SHERPA_FAKE_ALPHA": "CHANGE_ME",
                                   "SHERPA_FAKE_MID": "change_me"},
                           "calls": [_fn("_warn_change_me_placeholders")]},
    "warn_change_me_prod": {"env": {"SHERPA_ENV": "production", "OPENAI_FAKE_KEY": "CHANGE_ME_please"},
                            "calls": [_fn("_warn_change_me_placeholders")]},
    # ── 本番の認証無効
    "warn_auth_disabled_dev": {"env": {"SHERPA_AUTH_DISABLED": "1"}, "calls": [_fn("_warn_auth_disabled_in_production")]},
    "warn_auth_disabled_prod_unset": {"env": {"SHERPA_ENV": "production"}, "calls": [_fn("_warn_auth_disabled_in_production")]},
    "warn_auth_disabled_prod_set": {"env": {"SHERPA_ENV": " Prod ", "SHERPA_AUTH_DISABLED": "0"},
                                    "calls": [_fn("_warn_auth_disabled_in_production")]},
    # ── 複数 worker
    "warn_workers_default": {"calls": [_fn("_warn_multi_worker_chat_turns")]},
    "warn_workers_empty": {"env": {"SHERPA_UVICORN_WORKERS": ""}, "calls": [_fn("_warn_multi_worker_chat_turns")]},
    "warn_workers_one": {"env": {"SHERPA_UVICORN_WORKERS": "1"}, "calls": [_fn("_warn_multi_worker_chat_turns")]},
    "warn_workers_invalid": {"env": {"SHERPA_UVICORN_WORKERS": "two"}, "calls": [_fn("_warn_multi_worker_chat_turns")]},
    "warn_workers_many_dev": {"env": {"SHERPA_UVICORN_WORKERS": "2"}, "calls": [_fn("_warn_multi_worker_chat_turns")]},
    "warn_workers_many_prod": {"env": {"SHERPA_UVICORN_WORKERS": "4", "SHERPA_ENV": "prod"},
                               "calls": [_fn("_warn_multi_worker_chat_turns")]},
    # ── フォルダ選択のルート
    "warn_browse_roots_present": {"dirs": ["roots/one"], "env": {"SHERPA_BROWSE_ROOTS": "/nonexistent/fake-a:$BASE/roots/one"},
                                  "calls": [_fn("_warn_browse_roots_missing")]},
    "warn_browse_roots_missing": {"files": {"roots/file": "x"},
                                  "env": {"SHERPA_BROWSE_ROOTS": "/nonexistent/fake-a::$BASE/roots/file"},
                                  "calls": [_fn("_warn_browse_roots_missing")]},
    "warn_browse_roots_unreadable": {"dirs": ["locked/inner"], "chmod": {"locked": 0o000},
                                     "env": {"SHERPA_BROWSE_ROOTS": "$BASE/locked/inner"},
                                     "calls": [_fn("_warn_browse_roots_missing")]},
}
