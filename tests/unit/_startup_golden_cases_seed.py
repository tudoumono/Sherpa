"""起動時の処理の出力の固定のケース（env から設定への初回の投入）。名前・鍵は架空の短い文字列だけ。"""
from __future__ import annotations

from _startup_golden_cases import _fn, settings

INSERT_SQL = "INSERT INTO system_settings (key, value, updated_by) SELECT"
VALUE_SQL = "SELECT value FROM system_settings WHERE key=%s"


def applies(skip: tuple = ()) -> list:
    """投入の INSERT が `skip` 以外の鍵を書いた（RETURNING key が返る）とする規則。"""
    return [INSERT_SQL, lambda q, p: [] if p[0] in skip else [{"key": p[0]}]]


def current(values: dict) -> list:
    """書けなかった鍵の今の値（無い鍵は行なし）。"""
    return [VALUE_SQL, lambda q, p: [{"value": values[p[0]]}] if p[0] in values else []]


FAILS = [INSERT_SQL, {"raise": "op"}]
DOCS_SQL = "SELECT DISTINCT version FROM documents"
NO_DOCS = [DOCS_SQL, lambda q, p: []]
_FAKE_KEY = "sk-fakekey-001"

CASES: dict[str, dict] = {
    # ── 資格情報
    "seed_settings_db_down": {"db": "down", "calls": [_fn("_seed_settings_from_env")]},
    "seed_settings_marker_present": {"env": {"OPENAI_API_KEY": _FAKE_KEY},
                                     "db": [settings({"credential_seed_version": 1})], "calls": [_fn("_seed_settings_from_env")]},
    "seed_settings_marker_zero_counts": {"db": [settings({"credential_seed_version": 0}), applies()],
                                         "calls": [_fn("_seed_settings_from_env")]},
    "seed_settings_all_applied": {
        "env": {"OPENAI_API_KEY": f"  {_FAKE_KEY} ", "SHERPA_PERSONAL_API_KEYS": "Yes", "SHERPA_ALLOW_WEB_SEARCH": "0"},
        "db": [settings({"credential_seed_version": None}), NO_DOCS, applies()], "calls": [_fn("_seed_settings_from_env")]},
    "seed_settings_flags_true_words": {
        "env": {"SHERPA_PERSONAL_API_KEYS": " on ", "SHERPA_ALLOW_WEB_SEARCH": "TRUE"},
        "db": [settings({}), applies()], "calls": [_fn("_seed_settings_from_env")]},
    "seed_settings_blank_and_placeholder": {
        "env": {"OPENAI_API_KEY": "   ", "SHERPA_ALLOW_WEB_SEARCH": "maybe"},
        "db": [settings({}), applies()], "calls": [_fn("_seed_settings_from_env")]},
    "seed_settings_placeholder_key": {"env": {"OPENAI_API_KEY": " sk-REPLACE_ME "}, "db": [settings({}), applies()],
                                      "calls": [_fn("_seed_settings_from_env")]},
    "seed_settings_only_marker": {"db": [settings({}), applies()], "calls": [_fn("_seed_settings_from_env")]},
    "seed_settings_conflicts": {
        "env": {"OPENAI_API_KEY": _FAKE_KEY, "SHERPA_PERSONAL_API_KEYS": "1", "SHERPA_ALLOW_WEB_SEARCH": "1"},
        "db": [settings({}), NO_DOCS, applies(("openai_api_key", "personal_api_keys_allowed", "web_search_allowed")),
               current({"openai_api_key": "sk-other-002", "personal_api_keys_allowed": True})],
        "calls": [_fn("_seed_settings_from_env")]},
    "seed_settings_insert_fails": {"env": {"OPENAI_API_KEY": _FAKE_KEY}, "db": [settings({}), NO_DOCS, FAILS],
                                   "calls": [_fn("_seed_settings_from_env")]},
    # 埋め込みが自動のまま Ollama を使い資料があるとき、キーを取り込むと埋め込みが替わる＝何も書かず警告だけ（2 回目は警告しない）
    "seed_settings_embed_switch_held": {
        "env": {"OPENAI_API_KEY": _FAKE_KEY, "SHERPA_PERSONAL_API_KEYS": "1"},
        "db": [settings({}), [DOCS_SQL, lambda q, p: [{"version": "w1"}]], applies()],
        "calls": [_fn("_seed_settings_from_env"), _fn("_seed_settings_from_env")]},
    "seed_settings_embed_explicit_ollama": {
        "env": {"OPENAI_API_KEY": _FAKE_KEY},
        "db": [settings({"embed_provider": "ollama"}), applies()], "calls": [_fn("_seed_settings_from_env")]},
    # ── OLLAMA_URL
    "seed_ollama_db_down": {"db": "down", "calls": [_fn("_seed_ollama_url_from_env")]},
    "seed_ollama_marker_present": {"env": {"OLLAMA_URL": "http://ollama-fake.test:11434"},
                                   "db": [settings({"ollama_url_seed_version": 1})], "calls": [_fn("_seed_ollama_url_from_env")]},
    "seed_ollama_unset_marks": {"env": {"OLLAMA_URL": "  "}, "db": [settings({}), applies()],
                                "calls": [_fn("_seed_ollama_url_from_env")]},
    "seed_ollama_invalid": {"env": {"OLLAMA_URL": "http://user:pw@ollama-fake.test:11434/api"}, "db": [settings({})],
                            "calls": [_fn("_seed_ollama_url_from_env")]},
    "seed_ollama_applied": {"env": {"OLLAMA_URL": " HTTP://Ollama-Fake.test./ "}, "db": [settings({}), applies()],
                            "calls": [_fn("_seed_ollama_url_from_env")]},
    "seed_ollama_ipv6_https": {"env": {"OLLAMA_URL": "https://[::1]:8443"}, "db": [settings({}), applies()],
                               "calls": [_fn("_seed_ollama_url_from_env")]},
    "seed_ollama_not_applied": {"env": {"OLLAMA_URL": "http://ollama-fake.test:11434"},
                                "db": [settings({}), applies(("ollama_url",)), current({"ollama_url": "http://x.test:1"})],
                                "calls": [_fn("_seed_ollama_url_from_env")]},
    "seed_ollama_insert_fails": {"env": {"OLLAMA_URL": "http://ollama-fake.test:11434"}, "db": [settings({}), FAILS],
                                 "calls": [_fn("_seed_ollama_url_from_env")]},
    "seed_ollama_unset_insert_fails": {"db": [settings({}), FAILS], "calls": [_fn("_seed_ollama_url_from_env")]},
    # ── OpenAI の接続先
    "openai_candidate_values": {
        "env": {"OPENAI_BASE_URL": "https://gw-fake.test/v1/", "SHERPA_OPENAI_ENDPOINT_KIND": "Custom",
                "SHERPA_OPENAI_AUTH_HEADER": "API-KEY", "SHERPA_OPENAI_API_VERSION": " 2024-01-01 "},
        "calls": [_fn("_openai_endpoint_seed_candidate")]},
    "openai_candidate_empty": {"calls": [_fn("_openai_endpoint_seed_candidate")]},
    "openai_candidate_invalid": {"env": {"SHERPA_OPENAI_AUTH_HEADER": "basic"}, "calls": [_fn("_openai_endpoint_seed_candidate")]},
    "seed_openai_db_down": {"blocked": "old-reason", "db": "down", "calls": [_fn("_seed_openai_endpoint_from_env")]},
    "seed_openai_marker_unblocks": {"blocked": "old-reason", "db": [settings({"openai_endpoint_seed_version": 1})],
                                    "calls": [_fn("_seed_openai_endpoint_from_env")]},
    "seed_openai_marker_not_blocked": {"db": [settings({"openai_endpoint_seed_version": 1})],
                                       "calls": [_fn("_seed_openai_endpoint_from_env")]},
    "seed_openai_invalid_blocks": {"env": {"SHERPA_OPENAI_ENDPOINT_KIND": "azure"}, "db": [settings({})],
                                   "calls": [_fn("_seed_openai_endpoint_from_env")]},
    "seed_openai_empty_marks": {"blocked": "old-reason", "db": [settings({}), applies()],
                                "calls": [_fn("_seed_openai_endpoint_from_env")]},
    "seed_openai_applied": {
        "env": {"OPENAI_BASE_URL": "https://gw-fake.test/v1", "SHERPA_OPENAI_ENDPOINT_KIND": "azure",
                "SHERPA_OPENAI_API_VERSION": "2024-02-02"},
        "db": [settings({}), applies()], "calls": [_fn("_seed_openai_endpoint_from_env")]},
    "seed_openai_insert_fails": {"blocked": "old-reason", "env": {"SHERPA_OPENAI_AUTH_HEADER": "bearer"},
                                 "db": [settings({}), FAILS], "calls": [_fn("_seed_openai_endpoint_from_env")]},
    # ── 旧 VLM の Ollama 接続先
    "seed_vlm_db_down": {"db": "down", "calls": [_fn("_seed_vlm_ollama_url_from_env")]},
    "seed_vlm_marker_present": {"env": {"SHERPA_VLM_OLLAMA_URL": "http://vlm-fake.test:11434"},
                                "db": [settings({"vlm_ollama_url_seed_version": 1})], "calls": [_fn("_seed_vlm_ollama_url_from_env")]},
    "seed_vlm_unset": {"db": [settings({})], "calls": [_fn("_seed_vlm_ollama_url_from_env")]},
    "seed_vlm_invalid": {"env": {"SHERPA_VLM_OLLAMA_URL": "ftp://vlm-fake.test"}, "db": [settings({})],
                         "calls": [_fn("_seed_vlm_ollama_url_from_env")]},
    "seed_vlm_central_same": {"env": {"SHERPA_VLM_OLLAMA_URL": "http://vlm-fake.test"},
                              "db": [settings({"ollama_url": " http://VLM-fake.test:80 "}), applies()],
                              "calls": [_fn("_seed_vlm_ollama_url_from_env")]},
    "seed_vlm_central_differs": {"env": {"SHERPA_VLM_OLLAMA_URL": "http://vlm-fake.test:11434"},
                                 "db": [settings({"ollama_url": "http://central-fake.test:11434"}), applies()],
                                 "calls": [_fn("_seed_vlm_ollama_url_from_env")]},
    "seed_vlm_applied": {"env": {"SHERPA_VLM_OLLAMA_URL": "HTTPS://vlm-fake.test:9443/"},
                         "db": [settings({"ollama_url": ""}), applies()], "calls": [_fn("_seed_vlm_ollama_url_from_env")]},
    "seed_vlm_not_applied": {"env": {"SHERPA_VLM_OLLAMA_URL": "http://vlm-fake.test:11434"},
                             "db": [settings({}), applies(("ollama_url",))], "calls": [_fn("_seed_vlm_ollama_url_from_env")]},
    "seed_vlm_insert_fails": {"env": {"SHERPA_VLM_OLLAMA_URL": "http://vlm-fake.test:11434"},
                              "db": [settings({"ollama_url": "http://central-fake.test:1"}), FAILS],
                              "calls": [_fn("_seed_vlm_ollama_url_from_env")]},
    # ── 整数の env の読み方
    "env_int_in_range_values": {
        "env": {"SHERPA_FAKE_I1": " 5 ", "SHERPA_FAKE_I2": "x", "SHERPA_FAKE_I3": "0", "SHERPA_FAKE_I4": "11",
                "SHERPA_FAKE_I5": "1", "SHERPA_FAKE_I6": "10", "SHERPA_FAKE_I7": "", "SHERPA_FAKE_I8": "+3"},
        "calls": [_fn("_env_int_in_range", f"SHERPA_FAKE_I{i}", 1, 10) for i in range(1, 9)]
        + [_fn("_env_int_in_range", "SHERPA_FAKE_UNSET", 1, 10)]},
    # ── 調べる深さ
    "seed_depth_db_down": {"db": "down", "calls": [_fn("_seed_depth_profile_from_env")]},
    "seed_depth_marker_present": {"db": [settings({"depth_profile_seed_version": 1})], "calls": [_fn("_seed_depth_profile_from_env")]},
    "seed_depth_invalid_reasoning": {"env": {"SHERPA_CODEX_REASONING": " Extreme "}, "db": [settings({})],
                                     "calls": [_fn("_seed_depth_profile_from_env")]},
    "seed_depth_defaults": {"db": [settings({}), applies()], "calls": [_fn("_seed_depth_profile_from_env")]},
    "seed_depth_env_values": {"env": {"SHERPA_CODEX_REASONING": " HIGH", "SHERPA_GREP_MAX_HITS": "7",
                                      "SHERPA_READ_WINDOW": "9"},
                              "db": [settings({}), applies(("depth_profile_seed_version",))],
                              "calls": [_fn("_seed_depth_profile_from_env")]},
    "seed_depth_env_bounds": {"env": {"SHERPA_GREP_MAX_HITS": "1", "SHERPA_READ_WINDOW": "10"},
                              "db": [settings({}), applies()], "calls": [_fn("_seed_depth_profile_from_env")]},
    "seed_depth_env_over_max": {"env": {"SHERPA_GREP_MAX_HITS": "100000000", "SHERPA_READ_WINDOW": "100000000"},
                                "db": [settings({}), applies()], "calls": [_fn("_seed_depth_profile_from_env")]},
    "seed_depth_nothing_applied": {"db": [settings({}), applies(("grep_max_hits", "read_window", "codex_reasoning",
                                                               "depth_profile_seed_version"))],
                                   "calls": [_fn("_seed_depth_profile_from_env")]},
    "seed_depth_insert_fails": {"db": [settings({}), FAILS], "calls": [_fn("_seed_depth_profile_from_env")]},
    # ── 画面の運用設定
    "seed_screen_db_down": {"db": "down", "calls": [_fn("_seed_screen_settings_from_env")]},
    "seed_screen_marker_present": {"env": {"SHERPA_CHAT_MAX_TURNS_GLOBAL": "3"},
                                   "db": [settings({"screen_settings_seed_version": 1})],
                                   "calls": [_fn("_seed_screen_settings_from_env")]},
    "seed_screen_all_values": {
        "env": {"SHERPA_CHAT_MAX_TURNS_PER_USER": "16", "SHERPA_CHAT_MAX_TURNS_GLOBAL": "64",
                "SHERPA_WORKSPACE_MAX_BYTES": "1048576", "SHERPA_WORKSPACE_TTL_DAYS": "7",
                "SHERPA_ARMS": " unknown-arm , $ARM2, $ARM1, $ARM2 ,", "SHERPA_LEGACY_BACKEND": " libreoffice "},
        "db": [settings({}), applies()], "calls": [_fn("_seed_screen_settings_from_env")]},
    "seed_screen_out_of_range": {
        "env": {"SHERPA_CHAT_MAX_TURNS_PER_USER": "17", "SHERPA_CHAT_MAX_TURNS_GLOBAL": "0",
                "SHERPA_WORKSPACE_MAX_BYTES": "1", "SHERPA_WORKSPACE_TTL_DAYS": "-1",
                "SHERPA_ARMS": "unknown-arm", "SHERPA_LEGACY_BACKEND": "word"},
        "db": [settings({}), applies()], "calls": [_fn("_seed_screen_settings_from_env")]},
    "seed_screen_bounds_low": {
        "env": {"SHERPA_CHAT_MAX_TURNS_PER_USER": "1", "SHERPA_CHAT_MAX_TURNS_GLOBAL": "1", "SHERPA_ARMS": "",
                "SHERPA_LEGACY_BACKEND": "none"},
        "db": [settings({}), applies(("chat_max_turns_global",))], "calls": [_fn("_seed_screen_settings_from_env")]},
    "seed_screen_only_marker": {"db": [settings({}), applies()], "calls": [_fn("_seed_screen_settings_from_env")]},
    "seed_screen_insert_fails": {"env": {"SHERPA_LEGACY_BACKEND": "office_com"}, "db": [settings({}), FAILS],
                                 "calls": [_fn("_seed_screen_settings_from_env")]},
    # ── 個人設定の頭脳
    "seed_user_agent_db_down": {"env": {"SHERPA_AGENT": "codex"}, "db": "down", "calls": [_fn("_seed_user_agent_from_env")]},
    "seed_user_agent_marker_present": {"env": {"SHERPA_AGENT": "codex"}, "db": [settings({"user_agent_seed_version": 1})],
                                       "calls": [_fn("_seed_user_agent_from_env")]},
    "seed_user_agent_saved": {
        "env": {"SHERPA_AGENT": " Codex "},
        "db": [settings({}), ["UPDATE user_settings SET agent", [{"user_id": "u-alpha"}]],
               ["INSERT INTO user_settings (user_id, agent, updated_at)", [{"user_id": "u-beta"}, {"user_id": "u-gamma"}]]],
        "calls": [_fn("_seed_user_agent_from_env")]},
    "seed_user_agent_simple_not_saved": {"env": {"SHERPA_AGENT": "simple"}, "db": [settings({})],
                                         "calls": [_fn("_seed_user_agent_from_env")]},
    "seed_user_agent_zero": {"env": {"SHERPA_AGENT": "codex"}, "db": [settings({})], "calls": [_fn("_seed_user_agent_from_env")]},
    "seed_user_agent_already_marked_in_txn": {
        "env": {"SHERPA_AGENT": "codex"},
        "db": [settings({}), ["SELECT 1 FROM system_settings WHERE key=%s", [{"?column?": 1}]]],
        "calls": [_fn("_seed_user_agent_from_env")]},
    "seed_user_agent_legacy_name": {"env": {"SHERPA_AGENT": "OpenAI"}, "db": [settings({})],
                                    "calls": [_fn("_seed_user_agent_from_env")]},
    "seed_user_agent_unset": {"db": [settings({})], "calls": [_fn("_seed_user_agent_from_env")]},
    "seed_user_agent_write_fails": {"env": {"SHERPA_AGENT": "codex"},
                                    "db": [settings({}), ["UPDATE user_settings SET agent", {"raise": "op"}]],
                                    "calls": [_fn("_seed_user_agent_from_env")]},
    # ── 定数
    "seed_constants": {"calls": [{"get": n} for n in (
        "_SEED_ENV_KEYS", "_SEED_SECRET_KEYS", "_CREDENTIAL_SEED_MARKER_KEY", "_CREDENTIAL_SEED_VERSION",
        "_OLLAMA_URL_SEED_MARKER_KEY", "_OLLAMA_URL_SEED_VERSION", "_OPENAI_ENDPOINT_SEED_MARKER_KEY",
        "_OPENAI_ENDPOINT_SEED_VERSION", "_DEPTH_PROFILE_SEED_MARKER_KEY", "_DEPTH_PROFILE_SEED_VERSION",
        "_SCREEN_SETTINGS_SEED_MARKER_KEY", "_SCREEN_SETTINGS_SEED_VERSION", "_USER_AGENT_SEED_MARKER_KEY",
        "_USER_AGENT_SEED_VERSION", "_VLM_OLLAMA_URL_SEED_MARKER_KEY", "_VLM_OLLAMA_URL_SEED_VERSION",
        "WORKSPACE_MAINTENANCE_INTERVAL_SEC", "_auth_startup_audited")]},
}


def _arm_names() -> list[str]:
    from sherpa.ingest import arms
    return arms.known_arm_names()


def _fill_arms() -> None:
    names = _arm_names()
    env = CASES["seed_screen_all_values"]["env"]
    env["SHERPA_ARMS"] = env["SHERPA_ARMS"].replace("$ARM1", names[0]).replace("$ARM2", names[-1])


_fill_arms()
