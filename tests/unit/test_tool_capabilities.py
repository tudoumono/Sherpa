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


def test_mermaid_only_uses_same_build_managed_headless_shell(tmp_path, monkeypatch):
    from sherpa.providers.codex import tool_env

    for name in ("CHROME_PATH", "CHROMIUM_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(tool_env, "_TOOLS", tmp_path)
    root = tmp_path / "ms-playwright"
    chrome = root / "chromium-101/chrome-linux64/chrome"
    headless = root / "chromium_headless_shell-101/chrome-headless-shell-linux64/chrome-headless-shell"
    other = root / "chromium_headless_shell-102/chrome-headless-shell-linux64/chrome-headless-shell"
    for file in (chrome, other):
        file.parent.mkdir(parents=True)
        file.touch(mode=0o755)
    assert tool_env._mermaid_browser(str(chrome)) == chrome
    headless.parent.mkdir(parents=True)
    headless.symlink_to(other)
    assert tool_env._mermaid_browser(str(chrome)) == chrome
    headless.unlink()
    headless.touch(mode=0o755)
    assert tool_env._mermaid_browser(str(chrome)) == headless
    monkeypatch.setenv("CHROME_PATH", str(chrome))
    assert tool_env._mermaid_browser(str(chrome)) == chrome


def test_mermaid_diagnostics_do_not_include_raw_errors():
    from sherpa.providers.codex.tool_checks import _mermaid_failure

    before = _mermaid_failure(b"bwrap: No permissions to create a new namespace /private/sample")
    browser = _mermaid_failure(b"TargetCloseError: Target closed /private/sample")
    assert "Codex" in before and "Chromium" in browser
    assert "/private/sample" not in before + browser


def test_mermaid_browser_failure_prefers_specific_causes():
    from sherpa.providers.codex.tool_checks import _mermaid_failure

    for detail, message in [
        (b"No usable sandbox!", "隔離環境"),
        (b"Running as root without", "root"),
        (b"spawn /private/sample EACCES", "実行権限"),
        (b"error while loading shared libraries", "共有ライブラリ"),
        (b"Could not find Chrome", "導入先"),
        (b"No space left on device", "空き容量"),
    ]:
        reason = _mermaid_failure(b"Failed to launch /private/sample " + detail + b" Target closed")
        assert message in reason and "/private/sample" not in reason


def test_disabled_mermaid_excluded_from_sandbox_and_probe(tmp_path, monkeypatch):
    from sherpa.providers.codex import tool_checks, tool_env

    modules = tmp_path / "modules"
    monkeypatch.setattr(tool_env, "_MODULES", modules)
    for name in ("mmdc", "ast-grep"):
        path = modules / ".bin" / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("#!/bin/sh\nexit 1")
        path.chmod(0o755)
    settings = {tool_env.DISABLED_KEY: ["mmdc"]}
    home, tmp = tmp_path / "home", tmp_path / "run" / ".tmp"
    tmp.mkdir(parents=True)
    sandbox._write_codex_authoring_config(home, [], "medium", False, "test", None, system_settings=settings,
                                          direct_read_roots=[], link_auth=False, tool_tmp=tmp)
    config = tomllib.loads((home / "config.toml").read_text())
    fs = config["permissions"]["sherpa-authoring"]["filesystem"]
    assert fs[str(modules / ".bin/mmdc")] == "deny" and fs[str(modules)] == "read"
    assert "PUPPETEER_EXECUTABLE_PATH" not in config["shell_environment_policy"]["set"]
    assert not (tmp / "puppeteer.json").exists()
    names = {r["id"] for r in json.loads((tmp / "capabilities.json").read_text())["tools"]}
    assert "mmdc" not in names and "ast-grep" in names
    assert tool_checks.probe(["mmdc"], settings=settings)[0]["status"] == "skipped"


def test_disable_covers_alias_and_duplicate_installations(tmp_path, monkeypatch):
    from sherpa.providers.codex import tool_env

    modules = tmp_path / "modules"
    folders = [tmp_path / name / "bin" for name in ("one", "two")]
    monkeypatch.setattr(tool_env, "_SYSTEM", folders)
    monkeypatch.setattr(tool_env, "_MODULES", modules)
    for path in [*(d / "jq" for d in folders), folders[1] / "sg", modules / ".bin/ast-grep", modules / ".bin/sg"]:
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("#!/bin/sh\nexit 1")
        path.chmod(0o755)
    env = sandbox.tool_environment()
    blocked = env.disable({"ast-grep", "jq"})
    assert all(d / "jq" in blocked for d in folders)
    assert folders[1] / "sg" in blocked
    assert modules / ".bin/sg" in blocked and modules / ".bin/ast-grep" in blocked


def test_mermaid_probe_distinguishes_missing_browser_from_drawing_failure(tmp_path, monkeypatch):
    from sherpa.providers.codex import tool_checks, tool_env

    modules = tmp_path / "modules"
    monkeypatch.setattr(tool_env, "_MODULES", modules)
    monkeypatch.setattr(tool_env, "_NODE", tmp_path)
    for exe in (modules / ".bin/mmdc", tmp_path / "node"):
        exe.parent.mkdir(exist_ok=True, parents=True)
        exe.touch(mode=0o755)
    monkeypatch.setenv("CHROME_PATH", str(tmp_path / "node"))
    result = tool_checks.probe(["mmdc"])[0]
    stages = result["stages"]
    assert [step["status"] for step in stages] == ["ok", "ok", "ng"] + ["skipped"] * 5
    assert stages[2]["label"] == "Chromium"
    assert str(tmp_path) not in str(result)


def test_disabled_tools_skip_each_stage():
    from sherpa.providers.codex import tool_checks, tool_env

    names = list(tool_env.LABELS)
    rows = tool_checks.probe(names, settings={tool_env.DISABLED_KEY: names})
    assert len(rows) == len(names)
    for row in rows:
        assert row["stages"][0]["label"] == "利用設定"
        assert all(step["status"] == "skipped" for step in row["stages"])
