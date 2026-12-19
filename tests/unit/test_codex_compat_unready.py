"""`make codex-compat` が、道具のサーバー（HTTP の窓口）の無い環境を Codex CLI の互換の NG と見せずに準備不足として返すこと。"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from sherpa.mcp_http import endpoint

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "dev/codex_compat.py"


def _load():
    spec = importlib.util.spec_from_file_location("codex_compat_under_test", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _no_fake_server(*_a, **_k):
    raise AssertionError("窓口が無いのに偽の接続先と Codex を起こした")


def _unreachable(monkeypatch):
    cc = _load()
    monkeypatch.setattr(endpoint, "reachable", lambda *_a, **_k: False)
    monkeypatch.setattr(cc, "FakeEndpoint", _no_fake_server)
    return cc


def test_provider_turn_is_unready_without_the_tool_server(monkeypatch):
    cc = _unreachable(monkeypatch)
    r = cc.check_provider_turn(auth_header="bearer", api_version="", label_suffix="既定bearer")
    assert not r.ok and r.unready and "make start" in r.detail


def test_main_returns_unready_apart_from_ng(monkeypatch, capsys):
    cc = _unreachable(monkeypatch)
    for name in ("check_codex_present", "check_https_gate_static", "check_provider_lines_static"):
        monkeypatch.setattr(cc, name, lambda: cc.CheckResult("k", "l", True, "d"))
    assert cc.main() == 2
    out = capsys.readouterr().out
    assert "[準備不足]" in out and "NG があります" not in out and "[NG" not in out
