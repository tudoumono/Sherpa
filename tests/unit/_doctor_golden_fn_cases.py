"""環境の診断の検査の関数 1 つずつのケース（`_doctor_golden.function_payload` が流す）。名前・宛先・鍵は架空。

ケースの鍵: `fn`（部品 `scripts.doctor_parts` の検査の名前）・`args`／`kwargs` か `calls`（引数の組の列）・`world`（外の世界・
`_doctor_golden_cases` の冒頭を参照）。例外や `CheckResult` の列のように流すときに作る値は `Lazy` で書く。
"""
from __future__ import annotations

import socket
import urllib.error

from _doctor_golden import Lazy, make_exc

KEY = "sk-test-FAKE-central-0000000000000000"
SEED = {"openai_endpoint_seed_version": 1}
AZ = {"openai_endpoint_kind": "azure", "openai_base_url": "https://fake-resource.openai.azure.com/openai/v1"}
CUSTOM = {"openai_endpoint_kind": "custom", "openai_base_url": "https://llm.example.invalid/v1"}
OPENAI = {"cloud_provider": "openai", "openai_api_key": KEY, **SEED}
CATALOG = {"model_catalog": {
    "openai": {u: {"allowed": [f"dep-{u}"], "default": f"dep-{u}"} for u in ("chat", "render", "embed")},
    "codex": {"codex": {"allowed": ["dep-codex"], "default": "dep-codex"}},
}}
TAGS = ("/api/tags", {"models": [{"name": "qwen2.5:latest"}, {"name": "gpt-oss:20b"}]})
CHAT_OK = ("chat/completions", {"choices": [{"message": {"content": '{"ok":true}'}}]})
CODEX_OK = {"version": (0, "codex-cli 0.0.0-fake\n", ""), "login": (0, "Logged in\n", ""),
            "sandbox": (0, "SANDBOX_OK\nRG_OK\nKB_READONLY\n", "")}


def row(agent=None, cmp=None, url=None, key=False) -> dict:
    return {"agent": agent, "codex_model_provider": cmp, "ollama_url": url, "has_openai_key": key}


def fn(name: str, *args, world: dict | None = None, **kwargs) -> dict:
    return {"fn": name, "args": list(args), "kwargs": kwargs, "world": world or {}}


def calls(name: str, *arg_lists, world: dict | None = None) -> dict:
    return {"fn": name, "calls": [list(a) for a in arg_lists], "world": world or {}}


# ---- 例外の作り方（`_classify_llm_probe_failure` の入力）----

class _StatusError(Exception):
    def __init__(self, status):
        super().__init__("upstream said sk-test-FAKE-status-00000000000000")
        self.status_code = status


class _ExplodingStatus(Exception):
    @property
    def status_code(self):
        raise RuntimeError("getter exploded")


def _chained(outer: BaseException, cause: BaseException) -> BaseException:
    outer.__cause__ = cause
    return outer


def _context(outer: BaseException, ctx: BaseException) -> BaseException:
    outer.__context__ = ctx
    return outer


def _http(code) -> BaseException:
    return make_exc(f"http:{code}")


_PROBE_FAILURES = [
    Lazy(lambda dc: dc._MissingApiKeyError("no key")),
    Lazy(lambda dc: _http(401)), Lazy(lambda dc: _http(403)), Lazy(lambda dc: _http(404)),
    Lazy(lambda dc: _http(429)), Lazy(lambda dc: _http(500)), Lazy(lambda dc: _http(599)),
    Lazy(lambda dc: _http(302)),
    Lazy(lambda dc: _StatusError(401)), Lazy(lambda dc: _StatusError(499)), Lazy(lambda dc: _StatusError(600)),
    Lazy(lambda dc: _StatusError(True)), Lazy(lambda dc: _StatusError("500")), Lazy(lambda dc: _StatusError(None)),
    Lazy(lambda dc: _chained(RuntimeError("wrapped sk-test-FAKE-wrap-000000000000"), _http(401))),
    Lazy(lambda dc: _context(ValueError("ctx"), _StatusError(502))),
    Lazy(lambda dc: TimeoutError("slow")), Lazy(lambda dc: socket.timeout("slow")),
    Lazy(lambda dc: socket.gaierror(8, "no name")), Lazy(lambda dc: ConnectionRefusedError(61, "refused")),
    Lazy(lambda dc: urllib.error.URLError(socket.gaierror(8, "no name"))),
    Lazy(lambda dc: urllib.error.URLError(ConnectionRefusedError(61, "refused"))),
    Lazy(lambda dc: urllib.error.URLError(TimeoutError("slow"))),
    Lazy(lambda dc: _chained(RuntimeError("outer"), ConnectionRefusedError(61, "refused"))),
    Lazy(lambda dc: ConnectionResetError("reset")), Lazy(lambda dc: OSError("os")),
    Lazy(lambda dc: RuntimeError("rt")), Lazy(lambda dc: ValueError("val")), Lazy(lambda dc: KeyError("k")),
    Lazy(lambda dc: type("sk-test-FAKE-ClassName0000000000", (Exception,), {})("dyn")),
    Lazy(lambda dc: _ExplodingStatus("boom")),
]

_REFS = ["qwen2.5", "qwen2.5:7b", "Qwen2.5:Latest", "library/qwen2.5", "acme/qwen2.5:1b",
         "registry.ollama.ai/library/qwen2.5:latest", "registry.ollama.ai/qwen2.5",
         "host.example.invalid:5000/team/model:tag", "http://registry.ollama.ai/library/qwen2.5",
         "https://host.example.invalid/ns/model:v1", "http://qwen2.5", "https://library/qwen2.5",
         "a://b://c", "qwen2.5:", ":tag", "ns/", "registry.example.invalid:5000/qwen2.5", "ns.dot/model",
         "-bad", ".bad", "a/b/c/d", "m" * 80, "m" * 81, "h" * 350 + "/ns/m", "h" * 351 + "/ns/m",
         "qwen2.5\n", "ns//model", "_under/score_:t-1.2", "has space", 42]

_SANITIZE = ["plain text", "Authorization: Bearer \x1b[0msk-test-FAKE-ansi-000000000000000000",
             "line1\x1b[31mRED\x1b[0m\nline2\ttabbed\x00nul", "x" * 600, "  spaced   out  ",
             "http://user:pw@db.example.invalid:5432/x?api_key=sk-test-FAKE-q-000000000000",
             "api-key: sk-test-FAKE-hdr-0000000000000000000", 42, None, "ok sk-short"]

_REPORT_ROWS = [[["a", "A", "ok", "d1"], ["b", "B", "ng", "d2\nwith newline"], ["c", "C", "skip", "d3"]],
                [["a", "A", "ok", "fine"]], []]


def _results(rows):
    return Lazy(lambda dc: [dc.CheckResult(*r) for r in rows])


_TOOL_ROWS = [
    {"id": "libreoffice", "label": "LibreOffice", "installed": True, "version": "7.6.0-fake",
     "used_by": ["古い形式の変換"], "how_to_install": "パッケージで入れる", "detail": None},
    {"id": "office_com", "label": "Office 連携", "installed": True, "version": None,
     "used_by": ["変換"], "how_to_install": "Windows で", "detail": None},
    {"id": "ocr_worker", "label": "OCR ワーカー", "installed": False, "unknown": True, "version": None,
     "used_by": ["OCR"], "how_to_install": "make up", "detail": "DB が未初期化"},
    {"id": "ripgrep", "label": "ripgrep", "installed": False, "version": None,
     "used_by": ["Codex 調査"], "how_to_install": "同梱", "detail": "部品が見つかりません"},
    {"id": "marp", "label": "marp", "installed": False, "version": None,
     "used_by": ["スライド", "PDF"], "how_to_install": "npm", "detail": ""},
]

FUNCTIONS: dict[str, dict] = {
    # 共通境界
    "sanitize_text": calls("_sanitize_text", *[[s] for s in _SANITIZE]),
    "truthy": calls("_truthy", *[[v] for v in (None, "", "0", "1", " TRUE ", "yes", "on", "off", 1, 0)]),
    "probe_cloud_enabled_on": fn("probe_cloud_enabled", world={"env": {"PROBE_CLOUD": "Yes"}}),
    "probe_cloud_enabled_off": fn("probe_cloud_enabled", world={"env": {"PROBE_CLOUD": "no"}}),
    "first_line_or": calls("_first_line_or", ["first\nsecond", "fb"], [b"bytes line\nx", "fb"], ["", "fb"],
                           ["   ", "fb"], [None, "fb"], ["y" * 300, "fb"], [b"\xff\xfe bad", "fb"]),
    "format_report": calls("format_report", *[[_results(r)] for r in _REPORT_ROWS]),
    "second_path_purposes": calls("_second_path_purposes", ["openai"], ["ollama"]),
    "second_path_purposes_embed_off": calls("_second_path_purposes", ["openai"],
                                            world={"env": {"SHERPA_DISABLE_EMBED": "1"}}),
    # 接続先の設定
    "endpoint_status_none": fn("_openai_endpoint_status", None),
    "endpoint_status_marker": fn("_openai_endpoint_status", OPENAI),
    "endpoint_status_marker_azure": fn("_openai_endpoint_status", {**OPENAI, **AZ}),
    "endpoint_status_db_invalid": fn("_openai_endpoint_status", {**OPENAI, "openai_endpoint_kind": "bogus"}),
    "endpoint_status_no_marker_no_env": fn("_openai_endpoint_status", {"cloud_provider": "openai"}),
    "endpoint_status_no_marker_env_azure": fn("_openai_endpoint_status", {"openai_api_key": KEY},
                                              world={"env": {"OPENAI_BASE_URL": AZ["openai_base_url"],
                                                             "SHERPA_OPENAI_AUTH_HEADER": "api-key"}}),
    "endpoint_status_no_marker_db_wins": fn("_openai_endpoint_status", {"openai_base_url": CUSTOM["openai_base_url"]},
                                            world={"env": {"OPENAI_BASE_URL": AZ["openai_base_url"],
                                                           "SHERPA_OPENAI_ENDPOINT_KIND": "azure"}}),
    "endpoint_status_no_marker_env_bad_url": fn("_openai_endpoint_status", {},
                                                world={"env": {"OPENAI_BASE_URL": "ftp://user:pw@x.example.invalid"}}),
    "endpoint_status_no_marker_env_bad_kind": fn("_openai_endpoint_status", {},
                                                 world={"env": {"SHERPA_OPENAI_ENDPOINT_KIND": "bogus"}}),
    "endpoint_status_no_marker_merge_invalid": fn("_openai_endpoint_status", {"openai_endpoint_kind": "azure"}),
    # 選択中のクラウドの鍵
    "selected_key_none": fn("check_selected_provider_key", None, None),
    "selected_key_central": fn("check_selected_provider_key", OPENAI, [row("openai")]),
    "selected_key_personal": fn("check_selected_provider_key",
                                {**SEED, "cloud_provider": "openai", "personal_api_keys_allowed": True},
                                [row("openai", key=True), row("openai", key=True), row("ollama")]),
    "selected_key_personal_rows_none": fn("check_selected_provider_key",
                                          {**SEED, "cloud_provider": "openai", "personal_api_keys_allowed": True},
                                          None),
    "selected_key_explicit_missing": fn("check_selected_provider_key", {**SEED, "cloud_provider": "openai"},
                                        [row("ollama")]),
    "selected_key_consumed_missing": fn("check_selected_provider_key", SEED, [row("openai")]),
    "selected_key_unused": fn("check_selected_provider_key", SEED, [row("ollama")]),
    "selected_key_codex_azure_consumes": fn("check_selected_provider_key", {**SEED, **AZ}, [row("codex", "openai")]),
    "selected_key_codex_bad_kind_consumes": fn("check_selected_provider_key",
                                               {**SEED, "openai_endpoint_kind": "bogus"}, [row("codex")]),
    "selected_key_non_string_key": fn("check_selected_provider_key", {**OPENAI, "openai_api_key": {"k": 1}},
                                      [row("ollama")]),
    "selected_key_indeterminate": fn("check_selected_provider_key", OPENAI, [row("openai")],
                                     world={"faults": {"agent_constructs.effective_agent": "rows"}}),
    "selected_key_blocked_check_fails": fn("check_selected_provider_key", SEED, [row("ollama")],
                                           world={"faults": {"agent_constructs.runtime_blocked": "always"}}),
    "selected_key_gemini_default_blocked": fn("check_selected_provider_key", SEED, [row("gemini")]),
    "disabled_agents_none": fn("_disabled_agent_configs", {}, None),
    "disabled_agents_counts": fn("_disabled_agent_configs", OPENAI,
                                 [row("gemini"), row("BEDROCK"), row("openai"), row({"bad": 1})]),
    "disabled_agents_resolution_fails": fn("_disabled_agent_configs", OPENAI, [row("gemini")],
                                           world={"faults": {"agent_constructs.effective_agent": "always"}}),
    "disabled_agents_none_found": fn("_disabled_agent_configs", OPENAI, [row("openai")]),
    "agent_indeterminate": calls("_agent_resolution_indeterminate", [OPENAI, None], [OPENAI, [row("openai")]],
                                 world={"faults": {"agent_constructs.effective_agent": "rows"}}),
    "agent_indeterminate_default": calls("_agent_resolution_indeterminate", [OPENAI, [row("openai")]],
                                         world={"faults": {"agent_constructs.effective_agent": "default"}}),
    "consumed_purposes": calls("_consumed_llm_purposes", ["openai", OPENAI, [row("openai")]],
                               ["openai", OPENAI, [row("ollama")]], ["openai", SEED, [row("ollama")]],
                               ["openai", {**SEED, "cloud_provider": "openai", "personal_api_keys_allowed": True},
                                None],
                               ["openai", {**SEED, "cloud_provider": "openai", "personal_api_keys_allowed": True},
                                [row("ollama", key=True)]],
                               ["openai", {**SEED, **AZ}, [row("codex", "ollama"), row("codex", "openai")]],
                               ["ollama", OPENAI, [row("ollama")]]),
    "consumed_purposes_unresolvable": calls("_consumed_llm_purposes", ["openai", SEED, [row("ollama")]],
                                            world={"faults": {"agent_constructs.effective_agent": "always"}}),
    "consumed_purposes_blocked_check_fails": calls("_consumed_llm_purposes", ["openai", SEED, [row("openai")]],
                                                   world={"faults": {"agent_constructs.runtime_blocked": "always"}}),
    "personal_key_holders": calls("_personal_key_holder_count", ["openai", None, []], ["openai", SEED, None],
                                  ["openai", {"personal_api_keys_allowed": True, "cloud_provider": "gemini"},
                                   [row(key=True)]],
                                  ["openai", {"personal_api_keys_allowed": True}, [row(key=True), row(key=True)]]),
    "agent_actually_used": calls("_agent_actually_used", ["openai", OPENAI, None], ["openai", OPENAI, [row("ollama")]],
                                 ["ollama", OPENAI, [row("openai"), row("ollama")]], ["gemini", OPENAI, [row("gemini")]]),
    "agent_actually_used_unresolvable": calls("_agent_actually_used", ["openai", OPENAI, [row("ollama")]],
                                              world={"faults": {"agent_constructs.effective_agent": "rows"}}),
    "agent_actually_used_default_unresolvable": calls("_agent_actually_used", ["openai", OPENAI, []],
                                                      world={"faults": {"agent_constructs.effective_agent": "default"}}),
    "agent_actually_used_blocked_check_fails": calls("_agent_actually_used", ["openai", OPENAI, [row("openai")]],
                                                     world={"faults": {"agent_constructs.runtime_blocked": "always"}}),
    "consumed_purposes_rows_unresolvable": calls("_consumed_llm_purposes", ["openai", SEED, [row("ollama")]],
                                                 world={"faults": {"agent_constructs.effective_agent": "rows"}}),
    "log_redaction_nested": {"fn": "_log_redaction_active", "log_probe": True, "world": {}},
    # クラウドの最小の問い合わせ
    "cloud_probes_none": fn("check_cloud_llm_probes", None, None, True),
    "cloud_probes_retired": fn("check_cloud_llm_probes", {**OPENAI, "cloud_provider": "bedrock"}, [], True),
    "cloud_probes_unknown_selected": fn("check_cloud_llm_probes", {**OPENAI, "cloud_provider": "elsewhere"}, [], True),
    "cloud_probes_retired_before_selection": fn("check_cloud_llm_probes", {**OPENAI, "cloud_provider": "bedrock"}, [], True,
                                                world={"faults": {"keys.selected_cloud_provider": "empty"}}),
    "cloud_probes_indeterminate": fn("check_cloud_llm_probes", OPENAI, [row("openai")], True,
                                     world={"faults": {"agent_constructs.effective_agent": "always"}}),
    "cloud_probes_gate_closed": fn("check_cloud_llm_probes", OPENAI, [row("openai")], False),
    "cloud_probes_chat_direct_ok": fn("check_cloud_llm_probes", OPENAI, [row("openai")], True,
                                      world={"http": [CHAT_OK]}),
    "cloud_probes_stops_at_first_failure": fn("check_cloud_llm_probes", OPENAI, [row("ollama")], True,
                                              world={"http": [("chat/completions", {"raise": "http:500"})]}),
    "cloud_probes_personal_allowed_refused": fn("check_cloud_llm_probes", {**OPENAI, "personal_api_keys_allowed": True},
                                                [row("ollama")], True),
    "cloud_probes_azure_embed_unregistered": fn("check_cloud_llm_probes", {**OPENAI, **AZ}, [row("ollama")], False),
    "cloud_probes_azure_chat_unregistered": fn(
        "check_cloud_llm_probes", {**OPENAI, **AZ, "model_catalog": {"openai": {"embed": {"allowed": ["e"],
                                                                                          "default": "e"}}}},
        [row("openai")], False),
    "cloud_probes_azure_catalog_broken": fn("check_cloud_llm_probes", {**OPENAI, **AZ}, [row("openai")], True,
                                            world={"faults": {"model_catalog.resolve_model": "always:TypeError"}}),
    "cloud_probes_personal_holders": fn("check_cloud_llm_probes",
                                        {**SEED, "cloud_provider": "openai", "personal_api_keys_allowed": True},
                                        [row("openai", key=True)], True),
    "cloud_probes_unused": fn("check_cloud_llm_probes", SEED, [row("ollama")], True),
    "cloud_probes_codex_indirect": fn("check_cloud_llm_probes", {**SEED, **AZ, **CATALOG, "cloud_provider": "openai"},
                                      [row("codex", "openai")], True),
    "cloud_probes_missing_key_not_sent": fn("check_cloud_llm_probes", {**SEED, "cloud_provider": "openai"},
                                            [row("openai")], True),
    "run_raw_probe_codex_purpose": fn("_run_raw_llm_probe", "openai", {**OPENAI, **AZ, **CATALOG}, purpose="codex",
                                      world={"http": [CHAT_OK]}),
    "run_raw_probe_strict_retired": fn("_run_raw_llm_probe", "openai", {**OPENAI, "cloud_provider": "gemini"}),
    "classify_probe_failure": calls("_classify_llm_probe_failure", *[[e] for e in _PROBE_FAILURES]),
    "exc_type_label": calls("_exc_type_label", [Lazy(lambda dc: ValueError("v"))], [Lazy(lambda dc: KeyError("k"))]),
    "azure_deployment_reason": calls("_openai_azure_deployment_reason", ["chat", OPENAI], ["chat", {**OPENAI, **AZ}],
                                     ["embed", {**OPENAI, **AZ, **CATALOG}], ["render", {**OPENAI, **CUSTOM}],
                                     ["chat", {**OPENAI, "openai_endpoint_kind": "bogus"}]),
    "azure_deployment_reason_catalog_broken": calls("_openai_azure_deployment_reason", ["render", {**OPENAI, **AZ}],
                                                    world={"faults": {"model_catalog.resolve_model": "always"}}),
    "embed_static_check": calls("_embed_static_check", ["openai", OPENAI], ["openai", {**OPENAI, **AZ}],
                                ["ollama", OPENAI], ["openai", {**OPENAI, **AZ, **CATALOG}]),
    "embed_static_check_empty_model": calls("_embed_static_check", ["ollama", OPENAI], ["openai", {**OPENAI, **AZ}],
                                            world={"faults": {"model_catalog.resolve_model": "always"}}),
    # Codex の要否・worker のモデル
    "codex_required": calls("_codex_required", [None, []], [SEED, None], [OPENAI, []], [SEED, [row("ollama")]],
                            [SEED, [row("codex", "ollama"), row("codex", "ollama")]],
                            [SEED, [row("codex", "ollama"), row("codex")]]),
    "codex_required_default_codex": calls("_codex_required", [OPENAI, [row("ollama")]],
                                          world={"codex": CODEX_OK}),
    "codex_required_default_fails": calls("_codex_required", [OPENAI, [row("ollama")]],
                                          world={"faults": {"agent_constructs.effective_agent": "default"}}),
    "codex_required_rows_fail": calls("_codex_required", [OPENAI, [row("codex", "bogus")]],
                                      world={"faults": {"agent_constructs.effective_agent": "rows"}}),
    # Ollama
    "ollama_usages_unknown": calls("_resolve_ollama_usages", [None, []], [SEED, None]),
    "ollama_usages_default": fn("_resolve_ollama_usages", SEED, [row("ollama"), row("openai")]),
    "ollama_usages_codex_personal": fn("_resolve_ollama_usages", {**SEED, "ollama_url": "http://localhost:11434"},
                                       [row("codex", "ollama", "http://127.0.0.1:11500"), row("codex", "ollama"),
                                        row("codex", "openai", "http://127.0.0.1:11600")]),
    "ollama_usages_embed_on_ollama": fn("_resolve_ollama_usages",
                                        {**SEED, "embed_provider": "ollama", "ollama_embed_url": "http://127.0.0.1:11700"},
                                        []),
    "ollama_usages_embed_disabled": fn("_resolve_ollama_usages", {**SEED, "embed_provider": "ollama"}, [],
                                       world={"env": {"SHERPA_DISABLE_EMBED": "1"}}),
    "ollama_usages_url_not_string": fn("_resolve_ollama_usages", SEED, [row("codex", "ollama", {"u": 1})]),
    "ollama_usages_model_not_string": fn("_resolve_ollama_usages",
                                         {**SEED, "model_catalog": {"codex": {"codex": {"allowed": [], "default": ""}}}},
                                         [row("codex", "ollama")]),
    "ollama_usages_catalog_broken": fn("_resolve_ollama_usages", SEED, [],
                                       world={"faults": {"model_catalog.resolve_model": "always"}}),
    "ollama_usages_embed_cfg_broken": fn("_resolve_ollama_usages", SEED, [],
                                         world={"faults": {"embeddings.cfg": "always"}}),
    "ollama_usages_url_resolution_broken": fn("_resolve_ollama_usages", SEED, [row("codex", "ollama")],
                                              world={"faults": {"keys.resolve_ollama_url": "rows"}}),
    "ollama_usages_agent_broken": fn("_resolve_ollama_usages", SEED, [row("codex", "ollama")],
                                     world={"faults": {"agent_constructs.effective_agent": "rows"}}),
    "normalize_ollama_ref": calls("_normalize_ollama_ref", *[[r] for r in _REFS]),
    "ollama_ref_display": calls("_ollama_ref_display", [["registry.ollama.ai", "library", "m", "latest"]],
                                [["registry.ollama.ai", "team", "m", "t"]], [["h.example.invalid:1", "ns", "m", "t"]]),
    "probe_ollama_found": fn("_probe_ollama_usage", "http://localhost:11434", "qwen2.5", SEED, world={"http": [TAGS]}),
    "probe_ollama_same_repo_other_tags": fn(
        "_probe_ollama_usage", "http://localhost:11434", "library/qwen2.5:3b", SEED,
        world={"http": [("/api/tags", {"models": [{"name": "qwen2.5:7b"}, {"name": "qwen2.5"}, {"name": "x/qwen2.5:1b"},
                                                  {"name": "bad name"}, {"name": ""}, {"nope": 1}, "str"]})]}),
    "probe_ollama_missing": fn("_probe_ollama_usage", "http://localhost:11434", "llama3", SEED, world={"http": [TAGS]}),
    "probe_ollama_bad_ref": fn("_probe_ollama_usage", "http://localhost:11434", "bad ref:", SEED, world={"http": [TAGS]}),
    "probe_ollama_models_null": fn("_probe_ollama_usage", "http://localhost:11434", "qwen2.5", SEED,
                                   world={"http": [("/api/tags", {"models": None})]}),
    "probe_ollama_not_object": fn("_probe_ollama_usage", "http://localhost:11434", "qwen2.5", SEED,
                                  world={"http": [("/api/tags", [1, 2])]}),
    "probe_ollama_not_json": fn("_probe_ollama_usage", "http://localhost:11434", "qwen2.5", SEED,
                                world={"http": [("/api/tags", b"<html>")]}),
    "probe_ollama_refused": fn("_probe_ollama_usage", "http://localhost:11434", "qwen2.5", SEED),
    "probe_ollama_blocked_host": fn("_probe_ollama_usage", "http://u:p@ollama.example.invalid:11434/p?q=1", "qwen2.5",
                                    SEED, world={"http": [TAGS]}),
    "probe_ollama_allowlisted_host": fn("_probe_ollama_usage", "http://ollama.example.invalid:11434", "qwen2.5",
                                        {**SEED, "ollama_url": "http://ollama.example.invalid:11434"},
                                        world={"http": [TAGS]}),
    "probe_ollama_url_not_string": fn("_probe_ollama_usage", 42, "qwen2.5", SEED, world={"http": [TAGS]}),
    "ollama_probes_unknown": fn("check_ollama_probes", None, None),
    "ollama_probes_unused": fn("check_ollama_probes", SEED, []),
    "ollama_probes_many": fn("check_ollama_probes", {**SEED, "embed_provider": "ollama"},
                             [row("codex", "ollama", "http://127.0.0.1:11500")], world={"http": [TAGS]}),
    # Codex の CLI・認証
    "codex_indeterminate": fn("check_codex", OPENAI, [], True, True, "", True, indeterminate=True),
    "codex_missing_required": fn("check_codex", OPENAI, [], True, True, "", False),
    "codex_missing_optional": fn("check_codex", OPENAI, [], False, False, "（n）", False),
    "codex_version_empty_optional": fn("check_codex", OPENAI, [], False, False, "（n）", False,
                                       world={"codex": {**CODEX_OK, "version": (0, "", "")}}),
    "codex_version_stderr_required": fn("check_codex", OPENAI, [], True, True, "", False,
                                        world={"codex": {**CODEX_OK, "version": (3, "", "boom on stderr\n")}}),
    "codex_version_timeout": fn("check_codex", OPENAI, [], True, False, "", False,
                                world={"codex": {**CODEX_OK, "version": "timeout"}}),
    "codex_sys_none": fn("check_codex", None, [], True, True, "", False, world={"codex": CODEX_OK}),
    "codex_login_ok": fn("check_codex", OPENAI, [], True, True, "", False, world={"codex": CODEX_OK}),
    "codex_auth_bad_kind": calls("_check_codex_auth", [{**OPENAI, "openai_endpoint_kind": "bogus"}, [], True, "", False],
                                 [{**OPENAI, "openai_endpoint_kind": "bogus"}, [], False, "", False]),
    "codex_auth_login_fails_optional": fn("_check_codex_auth", OPENAI, [], False, "（n 件）", False,
                                          world={"codex": {**CODEX_OK, "login": (1, "", "Not logged in")}}),
    "codex_auth_login_fails_required": fn("_check_codex_auth", OPENAI, [], True, "", False,
                                          world={"codex": {**CODEX_OK, "login": (1, "", "")}}),
    "codex_auth_retired_strict": fn("_check_codex_auth", {**OPENAI, "cloud_provider": "gemini"}, [], True, "", False,
                                    world={"codex": CODEX_OK}),
    "codex_azure_missing_key_optional": fn("_check_codex_azure_compat", {**SEED, **AZ, **CATALOG,
                                                                         "cloud_provider": "openai"}, [], False, False),
    "codex_azure_non_key_reason": fn("_check_codex_azure_compat", {**SEED, **AZ, "cloud_provider": "openai"},
                                     [row("codex", key=True)], True, True),
    "codex_azure_sandbox_off": fn("_check_codex_azure_compat", {**OPENAI, **AZ, **CATALOG}, [], True, True,
                                  world={"env": {"SHERPA_CODEX_SANDBOX": "0"}}),
    "codex_azure_probe_off": fn("_check_codex_azure_compat", {**OPENAI, **AZ, **CATALOG}, [], True, False),
    "codex_azure_probe_ok": fn("_check_codex_azure_compat", {**OPENAI, **AZ, **CATALOG}, [], True, True,
                               world={"http": [CHAT_OK]}),
    "codex_azure_guarded": fn("_check_codex_azure_compat", {**OPENAI, **AZ}, [], True, True,
                              world={"faults": {"keys.resolve_api_key": "always"}}),
    "personal_key_holders_other_provider": calls("_personal_key_holder_count",
                                                 ["ollama", {"personal_api_keys_allowed": True}, [row(key=True)]]),
    "consumed_purposes_endpoint_kind_broken": calls(
        "_consumed_llm_purposes", ["openai", SEED, [row("codex", "openai")]], ["openai", SEED, [row("ollama")]],
        world={"codex": CODEX_OK, "faults": {"llm.openai_endpoint_kind": "always:ValueError"}}),
    "cloud_probes_blocked_check_fails": fn("check_cloud_llm_probes", OPENAI, [row("openai")], True,
                                           world={"http": [CHAT_OK],
                                                  "faults": {"agent_constructs.runtime_blocked": "always"}}),
    "azure_deployment_reason_kind_broken": calls("_openai_azure_deployment_reason", ["chat", {**OPENAI, **AZ}],
                                                 world={"faults": {"llm.openai_endpoint_kind": "always:ValueError"}}),
    "embed_static_check_model_empty": calls("_embed_static_check", ["openai", OPENAI], ["ollama", OPENAI],
                                            world={"faults": {"model_catalog.resolve_model": "empty"}}),
    "codex_azure_retired_after_gate": fn("_check_codex_azure_compat",
                                         {**OPENAI, **AZ, **CATALOG, "cloud_provider": "gemini"}, [], True, True),
    "codex_auth_kind_broken": calls("_check_codex_auth", [OPENAI, [], True, "", False], [OPENAI, [], False, "", False],
                                    world={"faults": {"llm.openai_endpoint_kind": "always:ValueError"}}),
    # サンドボックス・道具
    "sandbox_not_required": fn("check_codex_sandbox", False),
    "sandbox_no_codex": fn("check_codex_sandbox", True),
    "sandbox_ok": fn("check_codex_sandbox", True, world={"codex": CODEX_OK}),
    "sandbox_nonzero_with_ok_marker": fn("check_codex_sandbox", True,
                                         world={"codex": {**CODEX_OK, "sandbox": (1, "SANDBOX_OK\nRG_OK\n", "")}}),
    "mcp_http_ok": fn("check_mcp_http", True),
    "mcp_http_down": fn("check_mcp_http", True, world={"mcp_http": "down", "env": {"SHERPA_MCP_HTTP_PORT": "18765"}}),
    "mcp_http_port_taken": fn("check_mcp_http", True, world={"mcp_http": "other"}),
    "mcp_http_not_required": fn("check_mcp_http", False, world={"mcp_http": "down"}),
    "answer_worker_ok": fn("check_answer_worker"),
    "answer_worker_down": fn("check_answer_worker", world={"answer_worker": "down"}),
    "answer_worker_db_refused": fn("check_answer_worker", world={"pg": "refused"}),
    "required_tools_rows": fn("check_required_tools", world={"tools": _TOOL_ROWS}),
    "required_tools_empty": fn("check_required_tools"),
    "required_tools_raise": fn("check_required_tools", world={"tools": "raise"}),
    # 設定の読み取り
    "load_system_settings": calls("_load_system_settings", [False], [True], world={"settings": {"a": 1}}),
    "load_system_settings_fails": calls("_load_system_settings", [True], world={"pg": "refused"}),
    "load_users": calls("_load_active_user_configs", [False], [True], world={"users": [row("openai")]}),
    "load_users_fails": calls("_load_active_user_configs", [True], world={"pg_fail_tables": ["user_settings"]}),
    "es_kuromoji_skip": fn("check_es_kuromoji", False),
}
