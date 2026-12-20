"""調査・作成ツールの判定と実行境界。"""
from __future__ import annotations

import json
import tomllib

from sherpa import ops_checks
from sherpa.providers.codex import sandbox


def test_tools_refuse_personal_commands_and_keep_venv_deny(tmp_path, monkeypatch):
    marker = tmp_path / "executed"
    for name in ("jq", "mlr", "dot", "mmdc", "node", "ast-grep", "codex"):
        exe = tmp_path / name
        exe.write_text(f"#!/bin/sh\n/usr/bin/touch {marker}\n")
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("CHROME_PATH", str(tmp_path / "node"))
    home, tmp = tmp_path / "home", tmp_path / "run" / ".tmp"
    tmp.mkdir(parents=True)
    sandbox._write_codex_authoring_config(home, [], "medium", False, "test", None, system_settings={},
                                          direct_read_roots=[], link_auth=False, tool_tmp=tmp)
    config = tomllib.loads((home / "config.toml").read_text())
    env = config["shell_environment_policy"]["set"]
    assert env["MPLBACKEND"] == "Agg" and env["MPLCONFIGDIR"].startswith(str(tmp))
    assert str(tmp_path) not in env["PATH"].split(":")
    assert env.get("PUPPETEER_EXECUTABLE_PATH") != str(tmp_path / "node")
    data = (tmp / "capabilities.json").read_text()
    rows = {tool["id"]: tool for tool in json.loads(data)["tools"]}
    assert set(rows) == {"jq", "mlr", "ast-grep", "dot", "mmdc", "matplotlib"}
    assert not rows["matplotlib"]["available"] and str(tmp_path) not in data
    assert not marker.exists()


def test_tool_checks_are_individually_selected_and_offline():
    tools = [r for r in ops_checks.catalog() if r["path"] == "tools"]
    assert {r["id"] for r in tools} == {f"tools.{name}" for name in
                                       ("jq", "mlr", "ast-grep", "dot", "mmdc", "matplotlib")}
    assert all(not r["may_charge"] for r in tools)
    assert not ops_checks.investigation_checks(tools)


def test_chrome_for_testing_in_playwright_cache(tmp_path, monkeypatch):
    for key in ("CHROME_PATH", "CHROMIUM_PATH", "PLAYWRIGHT_BROWSERS_PATH"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / ".cache/ms-playwright"))
    browser = "Google Chrome for Testing"
    chrome = tmp_path / ".cache/ms-playwright/chromium-1248/chrome-mac-arm64" / f"{browser}.app/Contents/MacOS" / browser
    chrome.parent.mkdir(parents=True)
    chrome.touch(mode=0o755)
    assert sandbox._detect_chrome_path() == str(chrome)
