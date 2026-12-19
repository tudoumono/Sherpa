"""Codex のサンドボックス設定・MCP 予算・外部機能とモデル選択。"""
from __future__ import annotations

import inspect
import pathlib
import stat
import sys
import tomllib

import pytest
from _codex_workspace_authoring import (
    _TURN,
    _cfg,
    _codex_cli_present,
    _unit_compat_env,
)

from sherpa import agents as A
from sherpa import providers as providers_pkg
from sherpa.providers.codex import sandbox as SB


def test_codex_sandbox_flag_default_on_and_off(monkeypatch):
    import importlib
    monkeypatch.delenv("SHERPA_CODEX_SANDBOX", raising=False)
    importlib.reload(A)
    assert A._codex_sandbox_enabled() is True
    monkeypatch.setenv("SHERPA_CODEX_SANDBOX", "0")
    importlib.reload(A)
    assert A._codex_sandbox_enabled() is False
    monkeypatch.delenv("SHERPA_CODEX_SANDBOX", raising=False)
    importlib.reload(A)


# ===== config.toml（permission profile） =====

def test_codex_profile_config_confines_reads(tmp_path):
    cfg = _cfg(tmp_path, ["/kb/abs/path"], mcp=False)
    assert 'default_permissions = "sherpa-authoring"' in cfg
    assert '":root" = "deny"' in cfg
    assert '"/kb/abs/path" = "read"' in cfg
    assert '"." = "write"' in cfg
    assert "enabled = false" in cfg
    tomllib.loads(cfg)


def test_codex_clean_env_has_no_secrets_and_passes_proxy_only_when_set(monkeypatch, tmp_path):
    for k in SB._CODEX_PASSTHROUGH_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEO4J_PASSWORD", "should_not_leak")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")
    env = SB._codex_clean_env(tmp_path / "ch", tmp_path / "tmp")
    assert not any("NEO4J" in k or "PASSWORD" in k for k in env)
    assert "PATH" in env and "CODEX_HOME" in env
    assert "SHERPA_MCP_LEDGER_DIR" not in env
    assert "OPENAI_API_KEY" not in env
    assert not any(k in env for k in SB._CODEX_PASSTHROUGH_ENV if "NO_PROXY" not in k.upper())   # 未設定なのに透過しない（NO_PROXY だけは社内の宛先で常に渡る）

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:8080")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/ssl/certs/corp.pem")
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/etc/ssl/certs/corp.pem")
    monkeypatch.setenv("HTTP_PROXY", "")                    # 空文字は未設定扱い
    env = SB._codex_clean_env(tmp_path / "ch", tmp_path / "tmp")
    assert env["HTTPS_PROXY"] == "http://proxy.internal:8080"
    assert {"localhost", "127.0.0.1"} <= set(env["no_proxy"].split(","))
    assert env["SSL_CERT_FILE"] == env["NODE_EXTRA_CA_CERTS"] == "/etc/ssl/certs/corp.pem"
    assert "HTTP_PROXY" not in env and "ALL_PROXY" not in env
    assert "OPENAI_API_KEY" not in env and "NEO4J_PASSWORD" not in env


def test_venv_root_and_clean_env_path_prefix(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "prefix", "/fake/venv")
    monkeypatch.setattr(sys, "base_prefix", "/usr")
    assert SB._venv_root() == pathlib.Path("/fake/venv")
    monkeypatch.setattr(sys, "prefix", "/usr")
    assert SB._venv_root() is None

    monkeypatch.setattr(SB, "_venv_root", lambda: pathlib.Path("/fake/venv"))
    env = SB._codex_clean_env(tmp_path / "ch", tmp_path / "tmp")
    assert env["PATH"].startswith("/fake/venv/bin:")
    monkeypatch.setattr(SB, "_venv_root", lambda: None)
    env2 = SB._codex_clean_env(tmp_path / "ch2", tmp_path / "tmp2")
    assert "/fake/venv" not in env2["PATH"]


# ===== MCP ツール結果予算・hits/window の env =====

def test_resolve_mcp_budget_ceiling_and_plain_dict():
    """1 件あたりの予算は天井 64KiB に潰れ、管理画面の小さい値はそのまま効く。"""
    from sherpa.providers.codex.usage import _CODEX_MCP_TOOL_BUDGET_CEILING_BYTES, _resolve_mcp_budget
    assert _CODEX_MCP_TOOL_BUDGET_CEILING_BYTES == 64 * 1024
    assert _resolve_mcp_budget({})["SHERPA_MCP_TOOL_BUDGET_BYTES"] == str(64 * 1024)
    huge = _resolve_mcp_budget({"agentic_budget_per_result": 8 * 1024 * 1024})
    assert huge["SHERPA_MCP_TOOL_BUDGET_BYTES"] == str(64 * 1024)
    small = _resolve_mcp_budget({"agentic_budget_per_result": 16 * 1024})
    assert small["SHERPA_MCP_TOOL_BUDGET_BYTES"] == str(16 * 1024)
    result = _resolve_mcp_budget({})
    assert isinstance(result, dict)
    assert set(result) == {"SHERPA_MCP_TOOL_BUDGET_BYTES", "SHERPA_MCP_READER_BUDGET_BYTES",
                           "SHERPA_MCP_SEARCH_BUDGET_BYTES", "SHERPA_MCP_TOOL_MAX_HITS", "SHERPA_MCP_TOOL_WINDOW_CAP"}
    assert result["SHERPA_MCP_READER_BUDGET_BYTES"] == "30000"
    assert result["SHERPA_MCP_SEARCH_BUDGET_BYTES"] == "36000"
    assert small["SHERPA_MCP_SEARCH_BUDGET_BYTES"] == str(16 * 1024)
    assert small["SHERPA_MCP_READER_BUDGET_BYTES"] == str(16 * 1024)


def test_resolve_mcp_budget_hits_and_window():
    """標準は env 既定、「深く」は ×1.5、管理画面の基準値編集が API 経路と同じ優先順位で効く。"""
    from sherpa import agentic_search
    from sherpa.providers.codex.usage import _resolve_mcp_budget
    env = _resolve_mcp_budget({})
    assert env["SHERPA_MCP_TOOL_MAX_HITS"] == str(agentic_search.MAX_HITS)
    assert env["SHERPA_MCP_TOOL_WINDOW_CAP"] == str(agentic_search.READ_WINDOW)
    deep = _resolve_mcp_budget({}, "deep")
    assert deep["SHERPA_MCP_TOOL_MAX_HITS"] == str(int(agentic_search.MAX_HITS * 1.5))
    assert deep["SHERPA_MCP_TOOL_WINDOW_CAP"] == str(int(agentic_search.READ_WINDOW * 1.5))
    admin = _resolve_mcp_budget({"depth_base_grep_max_hits": 50, "depth_base_read_window": 60})
    assert admin["SHERPA_MCP_TOOL_MAX_HITS"] == "50" and admin["SHERPA_MCP_TOOL_WINDOW_CAP"] == "60"


# ===== config.toml の各種項目 =====

def test_config_disables_external_features(tmp_path):
    """外部アプリ・プラグイン・ブラウザ・コンピュータ操作は、ターンの設定と -c の両経路で無効になる。"""
    features = tomllib.loads(_cfg(tmp_path))["features"]
    assert set(SB.EXTERNAL_FEATURES_OFF) >= {"apps", "plugins", "browser_use", "computer_use"}
    assert all(features[f] is False for f in SB.EXTERNAL_FEATURES_OFF)
    args = SB.external_features_c_args()
    assert all(f"features.{f}=false" in args for f in SB.EXTERNAL_FEATURES_OFF)


def test_codex_home_and_config_perms_and_fail_closed_on_existing(tmp_path):
    """CODEX_HOME は 0700・config.toml は 0600。既存 config.toml があれば raise（古い config での起動を防ぐ）。"""
    ch = tmp_path / "ch"
    SB._write_codex_authoring_config(ch, ["/kb"], "low", True, "t", None, mcp_http=_TURN)
    assert stat.S_IMODE(ch.stat().st_mode) == 0o700
    assert stat.S_IMODE((ch / "config.toml").stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        SB._write_codex_authoring_config(ch, ["/kb"], "low", True, "t", None, mcp_http=_TURN)


@pytest.mark.parametrize("root,mcp", [
    ("/kb/world-root", True), ("/kb/world-root", False),
    ("/usr/share/sherpa-kb/some-world", True),   # `:minimal` 配下でも deny されない
])
def test_config_keeps_kb_root_read_regardless_of_layer(tmp_path, root, mcp):
    """層（探す対象）は Codex に強制しない: MCP 有無でも KB ルートは read のまま（層フィルタは MCP 側が担う）。"""
    cfg = _cfg(tmp_path, [root], mcp=mcp)
    assert f'"{root}" = "read"' in cfg
    assert f'"{root}" = "deny"' not in cfg
    assert ("[mcp_servers.sherpa]" in cfg) is mcp


def test_config_direct_read_roots_override_and_empty_denies(tmp_path, monkeypatch):
    sub = tmp_path / "scope" / "subtree"
    sub.mkdir(parents=True)
    secret = sub / ".env"
    secret.write_text("x")
    cfg = _cfg(tmp_path, ["/kb/should-not-appear"], mcp=False, name="o",
               direct_read_roots=[str(sub), "/derived/md/subtree"], sensitive_deny=[str(secret)])
    assert f'"{sub}" = "read"' in cfg and '"/derived/md/subtree" = "read"' in cfg
    assert '"/kb/should-not-appear" = "read"' not in cfg
    assert f'"{secret}" = "deny"' in cfg
    assert cfg.index(f'"{sub}" = "read"') < cfg.index(f'"{secret}" = "deny"')   # 秘匿 deny は read 行より後

    # direct_read_roots=[]（直読不許可・fail-closed）: KB root・派生 root・venv を read せず明示 deny
    kb, md, venv = tmp_path / "kb", tmp_path / "md", tmp_path / "venv"
    for d in (kb, md, venv):
        d.mkdir()
    monkeypatch.setattr(SB, "_venv_root", lambda: venv)
    cfg2 = _cfg(tmp_path, [str(kb)], mcp=False, name="e", direct_read_roots=[], deny_roots=[str(md)])
    assert f'"{kb}" = "read"' not in cfg2 and f'"{kb}" = "deny"' in cfg2
    assert f'"{md}" = "deny"' in cfg2
    assert f'"{venv}" = "read"' not in cfg2 and f'"{venv}" = "deny"' in cfg2
    # 不在の root への deny 行は書かない（起動失敗）
    cfg3 = _cfg(tmp_path, ["/kb"], mcp=False, name="e2", direct_read_roots=[])
    assert '"/kb" = "deny"' not in cfg3
    # 派生 root が KB root 配下: deny 済みフォルダ配下の deny 行は書かない
    monkeypatch.setattr(SB, "_venv_root", lambda: None)
    kb2 = tmp_path / "kb2"
    (kb2 / "derived" / "md").mkdir(parents=True)
    other = tmp_path / "other"
    other.mkdir()
    cfg4 = _cfg(tmp_path, [str(kb2)], mcp=False, name="e3", direct_read_roots=[],
                deny_roots=[str(kb2 / "derived" / "md"), str(other)])
    assert f'"{kb2}" = "deny"' in cfg4 and f'"{other}" = "deny"' in cfg4
    assert f'"{kb2 / "derived" / "md"}"' not in cfg4


def test_config_adds_venv_read_when_running_in_venv(monkeypatch, tmp_path):
    monkeypatch.setattr(SB, "_venv_root", lambda: pathlib.Path("/fake/venv"))
    ch = tmp_path / "ch"
    SB._write_codex_authoring_config(ch, ["/kb"], "low", False, "test", None)
    assert '"/fake/venv" = "read"' in (ch / "config.toml").read_text()
    monkeypatch.setattr(SB, "_venv_root", lambda: None)
    ch2 = tmp_path / "ch2"
    SB._write_codex_authoring_config(ch2, ["/kb"], "low", False, "test", None)
    assert "/fake/venv" not in (ch2 / "config.toml").read_text()


def test_config_root_denied_by_scope_has_no_read_line(tmp_path, monkeypatch):
    """範囲が KB にだけある（派生 root は root ごと deny）とき、その root の read 行を書かない（同一キー重複で TOML が壊れる）。"""
    kb, md = tmp_path / "kb", tmp_path / "md"
    (kb / "A").mkdir(parents=True)
    (kb / "B").mkdir()
    md.mkdir()
    monkeypatch.setattr(SB, "_venv_root", lambda: None)
    deny = SB._scope_deny_entries([str(kb), str(md)], ["A"])
    ch = tmp_path / "ch"
    SB._write_codex_authoring_config(ch, [str(kb)], "low", False, "test", None,
                                     direct_read_roots=[str(kb), str(md)], sensitive_deny=deny)
    cfg = (ch / "config.toml").read_text()
    tomllib.loads(cfg)
    assert f'"{md.resolve()}" = "deny"' in cfg and f'"{md.resolve()}" = "read"' not in cfg
    assert f'"{kb.resolve()}" = "read"' in cfg


# ===== 下調べ役を使わない config・AGENTS.md =====

def test_config_has_no_agents_sections(tmp_path):
    cfg = _cfg(tmp_path)
    assert "[agents" not in cfg and "default_subagent" not in cfg
    assert not (tmp_path / "ch" / "agent-roles").exists()


# ===== web_search の管理者許可×ユーザー希望 =====

def test_web_search_admin_allowed_reads_system_settings(monkeypatch):
    assert A._web_search_admin_allowed({}) is False
    assert A._web_search_admin_allowed({"web_search_allowed": False}) is False
    assert A._web_search_admin_allowed({"web_search_allowed": True}) is True

    def _boom():
        raise RuntimeError("db down")

    monkeypatch.setattr("sherpa.store.get_system_settings", _boom)
    assert A._web_search_admin_allowed() is False       # DB 不達は安全側（env へフォールバックしない）


@pytest.mark.parametrize("admin,user,expect_disabled", [
    (False, False, True), (False, True, True), (True, False, True), (True, True, False)])
def test_web_search_gating_matrix(tmp_path, admin, user, expect_disabled):
    """管理者許可 AND ユーザー希望のときだけ有効。sandbox（config.toml）・fallback（-c 引数）・単一の真実源が一致する。"""
    sysset = {"web_search_allowed": admin}
    assert (SB._web_search_disabled_value(user, system_settings=sysset) == "disabled") is expect_disabled
    cfg = _cfg(tmp_path, mcp=False, web_search_enabled=user, system_settings=sysset)
    assert ('web_search = "disabled"' in cfg) is expect_disabled
    tomllib.loads(cfg)
    assert SB._web_search_c_args(user, sysset) == (["-c", 'web_search="disabled"'] if expect_disabled else [])


def test_web_search_defaults_and_ollama_construct(tmp_path):
    """省略時は常に disabled。Codex(Ollama) 構成は管理者許可＋ユーザー希望でも disabled のまま。"""
    assert 'web_search = "disabled"' in _cfg(tmp_path, mcp=False, system_settings={}, name="d")
    cfg = _cfg(tmp_path, mcp=False, name="o", web_search_enabled=True,
               ollama_base_url="http://localhost:11434", system_settings={"web_search_allowed": True})
    assert 'web_search = "disabled"' in cfg
    assert "[model_providers.sherpa-ollama]" in cfg


def test_codex_provider_web_search_field_and_select_provider_wiring():
    assert A.CodexProvider(web_search=True)._web_search is True
    assert A.CodexProvider()._web_search is False
    assert "codex_web_search" in inspect.getsource(providers_pkg._select_provider)


# ===== Codex(Ollama) 構成 =====

def test_codex_openai_config_has_no_model_provider(tmp_path):
    txt = _cfg(tmp_path, ["/mnt/c/test"], mcp=False)
    assert "model_provider" not in txt and "model_providers" not in txt


def test_codex_ollama_config_points_at_configured_url(tmp_path):
    """独自 id で定義（組み込み `ollama` は予約語）・末尾スラッシュ正規化＋/v1・wire_api=responses（chat は廃止）。"""
    txt = _cfg(tmp_path, ["/mnt/c/test"], mcp=False, ollama_base_url="http://127.0.0.1:11500/")
    assert 'model_provider = "sherpa-ollama"' in txt
    assert "[model_providers.sherpa-ollama]" in txt
    assert 'base_url = "http://127.0.0.1:11500/v1"' in txt
    assert 'wire_api = "responses"' in txt and 'wire_api = "chat"' not in txt


def test_codex_ollama_selection_and_blocked_destination(monkeypatch):
    from sherpa.providers import _select_provider, _UnwiredProvider
    monkeypatch.setattr("sherpa.store.get_system_settings", lambda: {
        "model_catalog": {"codex": {"codex": {"allowed": ["gpt-oss:20b"], "default": "gpt-oss:20b"}}}})
    p = _select_provider({"agent": "codex", "codex_model_provider": "ollama", "ollama_url": "http://localhost:11434"})
    assert p._ollama_base_url == "http://localhost:11434"
    assert _select_provider({"agent": "codex", "codex_model_provider": "openai"})._ollama_base_url is None
    # 許可されていない接続先（loopback でも allowlist でもない）は起動せず未接続
    blocked = _select_provider({"agent": "codex", "codex_model_provider": "ollama",
                                "ollama_url": "http://198.51.100.7:11434"})
    assert isinstance(blocked, _UnwiredProvider)
