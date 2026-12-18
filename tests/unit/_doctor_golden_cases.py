"""環境の診断の出力の固定のケース（`_doctor_golden` が流す）。名前・宛先・鍵は架空（宛先は `example.invalid`・鍵は `sk-test-FAKE-…`）。

- `RUN_ALL`: `run_all`・`format_report`・`main` を 1 つの外の世界で流すケース。
- `FUNCTIONS`: 検査の関数 1 つを呼ぶケース（`_doctor_golden_fn_cases`）。

外の世界の書き方（`_doctor_golden.world` が読む鍵）: `settings`（system_settings の鍵と値）・`users`（有効な利用者の行）・
`pg`／`neo4j`（`ok` か失敗の種類）・`pg_fail_tables`・`es`（`root`・`plugins` の応答）・`http`（URL の部分と応答の組の列）・
`codex`（無ければ未導入。`version`・`login`・`sandbox` の `(終了コード, 標準出力, 標準エラー)`）・`codex_auth_json`・`env`・
`tools`（道具の導入状況の行）・`faults`（依存先を失敗させる・`_doctor_golden._faulty`）・`probe_cloud`。
"""
from __future__ import annotations

from _doctor_golden_fn_cases import FUNCTIONS  # noqa: F401  (`_doctor_golden` が読む)

KEY = "sk-test-FAKE-central-0000000000000000"
SEED = {"openai_endpoint_seed_version": 1}
AZ = {"openai_endpoint_kind": "azure", "openai_base_url": "https://fake-resource.openai.azure.com/openai/v1"}
CUSTOM = {"openai_endpoint_kind": "custom", "openai_base_url": "https://llm.example.invalid/v1"}
CATALOG = {"model_catalog": {
    "openai": {u: {"allowed": [f"dep-{u}"], "default": f"dep-{u}"} for u in ("chat", "render", "embed")},
    "codex": {"codex": {"allowed": ["dep-codex"], "default": "dep-codex"}},
}}
TAGS = ("/api/tags", {"models": [{"name": "qwen2.5:latest"}, {"name": "gpt-oss:20b"}, {"name": "bge-m3:latest"},
                                  {"name": "gpt-5.5:latest"}]})
CHAT_OK = ("chat/completions", {"choices": [{"message": {"content": '{"ok":true}'}}]})
CODEX_OK = {"version": (0, "codex-cli 0.0.0-fake\n", ""), "login": (0, "Logged in using ChatGPT\n", ""),
            "sandbox": (0, "SANDBOX_OK\nRG_OK\nKB_READONLY\n", "")}
TOOLS = [
    {"id": "libreoffice", "label": "LibreOffice", "installed": True, "version": "7.6.0-fake",
     "used_by": ["古い形式の変換", "図の読み取り"], "how_to_install": "パッケージで入れる", "detail": None},
    {"id": "marp", "label": "スライド変換ツール", "installed": True, "version": None,
     "used_by": ["スライドの出力"], "how_to_install": "npm で入れる", "detail": None},
    {"id": "ocr_worker", "label": "OCR ワーカー", "installed": False, "version": None, "unknown": True,
     "used_by": ["画像内の文字の読み取り"], "how_to_install": "make up", "detail": "DB が未初期化のため確認できません"},
    {"id": "bwrap", "label": "bubblewrap", "installed": False, "version": None,
     "used_by": ["Codex 調査"], "how_to_install": "同梱を使う", "detail": "部品が見つかりません"},
    {"id": "chromium", "label": "Chromium", "installed": False, "version": None,
     "used_by": ["スライドの出力"], "how_to_install": "playwright で入れる", "detail": None},
]


def row(agent=None, cmp=None, url=None, key=False) -> dict:
    return {"agent": agent, "codex_model_provider": cmp, "ollama_url": url, "has_openai_key": key}


def case(**kw) -> dict:
    spec = {"settings": {}, "users": [], "http": [TAGS]}
    spec.update(kw)
    return spec


def _openai(**extra) -> dict:
    return {"cloud_provider": "openai", "openai_api_key": KEY, **SEED, **extra}


RUN_ALL: dict[str, dict] = {
    # ストアの疎通
    "stores_all_down": case(pg="refused", neo4j="timeout", es={"root": {"raise": "dns"}}, tools="raise", http=[]),
    "pg_auth_error_carries_secret": case(
        pg="auth:password authentication failed (password=sk-test-FAKE-pg-000000000000000000)", neo4j="dns"),
    "es_root_null": case(settings=SEED, es={"root": None}),
    "es_root_number": case(settings=SEED, es={"root": 42}),
    "es_root_without_version": case(settings=SEED, es={"root": {"tagline": "x", "version": {"number": ""}}}),
    "es_without_kuromoji": case(settings=SEED, es={"plugins": [{"component": "analysis-icu"}, "junk"]}),
    "es_plugins_not_a_list": case(settings=SEED, es={"plugins": {"component": "analysis-kuromoji"}}),
    "es_plugins_unreachable": case(settings=SEED, es={"plugins": {"raise": "timeout"}}),
    # 設定の読み取り
    "system_settings_unreadable": case(pg_fail_tables=["system_settings"], codex=CODEX_OK),
    "user_settings_unreadable": case(settings=_openai(), pg_fail_tables=["user_settings"], codex=CODEX_OK),
    # Ollama だけの構成
    "ollama_only_no_codex": case(settings=SEED, users=[row("ollama")]),
    "ollama_unreachable": case(settings=SEED, users=[row("ollama")], http=[("/api/tags", {"raise": "refused"})]),
    "ollama_tag_mismatch": case(settings=SEED, users=[row("ollama")],
                                http=[("/api/tags", {"models": [{"name": "qwen2.5:7b"}, {"name": "qwen2.5:14b"}]})]),
    "ollama_malformed_tags": case(settings=SEED, http=[("/api/tags", {"models": "nope"})]),
    "ollama_blocked_personal_url": case(
        settings={**SEED, "cloud_provider": "openai"}, codex=CODEX_OK,
        users=[row("codex", "ollama", "http://user:pw@ollama.example.invalid:11434/x?token=sk-test-FAKE-url-0000000000")]),
    "codex_ollama_two_urls": case(
        settings={**SEED, "ollama_url": "http://localhost:11434"}, codex=CODEX_OK,
        users=[row("codex", "ollama", "http://127.0.0.1:11500"), row("codex", "ollama")]),
    "embed_on_ollama": case(settings={**SEED, "embed_provider": "ollama"}, users=[row("ollama")]),
    # OpenAI（既定の接続先）
    "openai_central_key_probe_off": case(settings=_openai(), users=[row("openai")], codex=CODEX_OK),
    "openai_probe_ok": case(settings=_openai(), users=[row("openai")], http=[TAGS, CHAT_OK], probe_cloud=True),
    "openai_probe_401": case(settings=_openai(), users=[row("openai")],
                             http=[TAGS, ("chat/completions", {"raise": "http:401"})], probe_cloud=True),
    "openai_probe_500": case(settings=_openai(), users=[row("openai")],
                             http=[TAGS, ("chat/completions", {"raise": "http:503"})], probe_cloud=True),
    "openai_probe_timeout": case(settings=_openai(), users=[row("openai")],
                                 http=[TAGS, ("chat/completions", {"raise": "timeout"})], probe_cloud=True),
    "openai_probe_error_text_has_key": case(
        settings=_openai(), users=[row("openai")], probe_cloud=True,
        http=[TAGS, ("chat/completions", {"raise": f"runtime:invalid key {KEY}"})]),
    "openai_second_path_only": case(settings=_openai(), users=[row("ollama")], http=[TAGS, CHAT_OK],
                                    probe_cloud=True),
    "openai_embed_disabled": case(settings=_openai(), users=[row("ollama")], http=[TAGS, CHAT_OK],
                                  probe_cloud=True, env={"SHERPA_DISABLE_EMBED": "1"}),
    "openai_explicit_without_key": case(settings={**SEED, "cloud_provider": "openai"}, users=[row("openai")],
                                        probe_cloud=True),
    "openai_placeholder_key": case(settings=_openai(openai_api_key="sk-REPLACE_ME"), users=[row("openai")],
                                   probe_cloud=True),
    "openai_default_left_unused": case(settings=SEED, users=[row("ollama")], probe_cloud=True),
    "personal_keys_only": case(settings={**SEED, "cloud_provider": "openai", "personal_api_keys_allowed": True},
                               users=[row("openai", key=True), row("openai")], probe_cloud=True),
    "retired_cloud_provider": case(settings={**SEED, "cloud_provider": "gemini", "openai_api_key": KEY},
                                   users=[row("openai")], codex=CODEX_OK, probe_cloud=True),
    "disabled_agents": case(settings=_openai(), users=[row("gemini"), row("bedrock"), row("openai")]),
    # Azure・独自の接続先
    "azure_deployment_unregistered": case(settings=_openai(**AZ), users=[row("openai")], probe_cloud=True),
    "azure_registered_codex_probe": case(
        settings=_openai(**AZ, **CATALOG), users=[row("openai"), row("codex", "openai")], codex=CODEX_OK,
        http=[TAGS, CHAT_OK], probe_cloud=True),
    "azure_registered_codex_probe_off": case(
        settings=_openai(**AZ, **CATALOG), users=[row("codex", "openai")], codex=CODEX_OK, http=[TAGS, CHAT_OK]),
    "azure_codex_probe_fails": case(
        settings=_openai(**AZ, **CATALOG), users=[row("codex", "openai")], codex=CODEX_OK, probe_cloud=True,
        http=[TAGS, ("chat/completions", {"raise": "http:404"})]),
    "azure_codex_personal_key": case(
        settings={**SEED, **AZ, **CATALOG, "cloud_provider": "openai", "personal_api_keys_allowed": True},
        users=[row("codex", "openai", key=True)], codex=CODEX_OK, probe_cloud=True),
    "azure_codex_indirect_without_key": case(
        settings={**SEED, **AZ, **CATALOG, "cloud_provider": "openai"}, users=[row("codex", "openai")],
        codex=CODEX_OK, probe_cloud=True),
    "custom_endpoint_codex": case(settings=_openai(**CUSTOM, **CATALOG), users=[row("codex", "openai")],
                                  codex=CODEX_OK),
    # 接続先の設定（初回起動前・不正）
    "no_marker_env_azure": case(settings={"cloud_provider": "openai", "openai_api_key": KEY}, users=[row("openai")],
                                env={"OPENAI_BASE_URL": AZ["openai_base_url"]}, probe_cloud=True),
    "no_marker_env_kind_invalid": case(settings={"cloud_provider": "openai", "openai_api_key": KEY},
                                       env={"SHERPA_OPENAI_ENDPOINT_KIND": "bogus"}, codex=CODEX_OK,
                                       users=[row("codex", "openai")], probe_cloud=True),
    "no_marker_merged_invalid": case(settings={"cloud_provider": "openai", "openai_endpoint_kind": "azure"},
                                     users=[row("openai")]),
    "db_endpoint_invalid": case(settings=_openai(openai_endpoint_kind="bogus"), users=[row("codex", "openai")],
                                codex=CODEX_OK, probe_cloud=True),
    # Codex の CLI・認証・サンドボックス
    "codex_auth_json_default_codex": case(settings=SEED, codex=CODEX_OK, codex_auth_json=True),
    "codex_login_fails_with_secret": case(
        settings=_openai(), users=[row("codex")],
        codex={**CODEX_OK, "login": (1, "", "error: Bearer sk-test-FAKE-login-00000000000000000 rejected")}),
    "codex_version_fails_not_required": case(settings=SEED, users=[row("ollama")],
                                             codex={**CODEX_OK, "version": (1, "", "")}),
    "codex_required_by_ext_jobs": case(settings=SEED, users=[row("ollama")], ext_jobs=True,
                                       codex={**CODEX_OK, "version": (1, "", "")}),
    "codex_version_raises_required": case(settings=_openai(), users=[row("codex")],
                                          codex={**CODEX_OK, "version": "oserror:exec format error"}),
    "codex_version_prints_secret": case(
        settings=_openai(), users=[row("codex")],
        codex={**CODEX_OK, "version": (0, "codex 1.0 token=sk-test-FAKE-version-000000000000000\x1b[0m\n", "")}),
    "codex_missing_but_required": case(settings=_openai(), users=[row("codex")]),
    "codex_ollama_only": case(settings=SEED, users=[row("codex", "ollama")], codex=CODEX_OK),
    "codex_sandbox_kb_writable": case(settings=_openai(), users=[row("codex")],
                                      codex={**CODEX_OK, "sandbox": (0, "SANDBOX_OK\nRG_OK\nKB_WRITABLE\n", "")}),
    "codex_sandbox_without_rg": case(settings=_openai(), users=[row("codex")],
                                     codex={**CODEX_OK, "sandbox": (0, "SANDBOX_OK\nRG_MISSING\nKB_READONLY\n", "")}),
    "codex_sandbox_userns_blocked": case(
        settings=_openai(), users=[row("codex")],
        codex={**CODEX_OK, "sandbox": (1, "", "bwrap: Failed RTM_NEWADDR: Operation not permitted")}),
    "codex_sandbox_uid_map": case(settings=_openai(), users=[row("codex")],
                                  codex={**CODEX_OK, "sandbox": (1, "", "bwrap: setting up uid_map: denied")}),
    "codex_sandbox_execvp": case(
        settings=_openai(), users=[row("codex")],
        codex={**CODEX_OK, "sandbox": (1, "", "bwrap: execvp /nonexistent-fake-codex/bin/codex: No such file")}),
    "codex_sandbox_other_error": case(settings=_openai(), users=[row("codex")],
                                      codex={**CODEX_OK, "sandbox": (2, "", "\n")}),
    "codex_sandbox_timeout": case(settings=_openai(), users=[row("codex")], codex={**CODEX_OK, "sandbox": "timeout"}),
    "codex_sandbox_raises": case(settings=_openai(), users=[row("codex")],
                                 codex={**CODEX_OK, "sandbox": "oserror:no such file"}),
    "codex_sandbox_disabled": case(settings=_openai(), users=[row("codex")], codex=CODEX_OK,
                                   env={"SHERPA_CODEX_SANDBOX": "0"}),
    # 設定の解決が壊れている
    "agent_resolution_fails_everywhere": case(settings=_openai(), users=[row("openai")], codex=CODEX_OK,
                                              faults={"agent_constructs.effective_agent": "always"}, probe_cloud=True),
    "agent_resolution_fails_for_rows": case(settings=_openai(), users=[row("openai")], codex=CODEX_OK,
                                            faults={"agent_constructs.effective_agent": "rows"}, probe_cloud=True),
    "model_catalog_broken": case(settings=_openai(**AZ), users=[row("codex", "openai")], codex=CODEX_OK,
                                 faults={"model_catalog.resolve_model": "always:TypeError"}, probe_cloud=True),
    # 道具・ログ
    "tools_mixed": case(settings=SEED, tools=TOOLS),
    "log_redaction_on_store_failures": case(pg="oserror:dsn host=db.example.invalid password=sk-test-FAKE-log-0000",
                                            neo4j="auth:bad credentials sk-test-FAKE-neo-00000000000", http=[]),
}
