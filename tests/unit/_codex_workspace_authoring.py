"""Codex の個人書込試験で使う環境・設定と偽 codex。"""
from __future__ import annotations

import json
import os
import shutil

import _call_facts_fake
import pytest
from _fake_bin import write_fake

from sherpa import agents as A
from sherpa import codex_agents_md
from sherpa.providers.codex import mcp_http_turn as MT
from sherpa.providers.codex import sandbox as SB


# 互換モード＋fixtures はテスト実行中だけ有効化する（モジュールレベルの os.environ 直書きは
# 一括 collection 時にプロセス全体へ漏れ、後続テストの認証を無効化する）。
@pytest.fixture(autouse=True)
def _unit_compat_env(monkeypatch):
    monkeypatch.setenv("SHERPA_USE_FIXTURES", "1")
    monkeypatch.setenv("SHERPA_AUTH_DISABLED", "1")


@pytest.fixture(autouse=True)
def _codex_cli_present(monkeypatch):
    """`_select_provider` の codex 分岐が見る `shutil.which("codex")` を「ある」に固定する。"""
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/codex" if name == "codex" else None)


_TURN = MT.HttpTurn(MT.STATE_HTTP, 8765)   # 道具を足す設定に要る窓口の鍵の代わり（鍵の値は config.toml に出ない）


def _cfg(tmp_path, kb_roots=("/kb",), mcp=True, name="ch", **kw) -> str:
    """config.toml を生成してその本文を返す（同一テスト内の複数生成は name で分ける）。"""
    ch = tmp_path / name
    if mcp:
        kw.setdefault("mcp_http", _TURN)
    SB._write_codex_authoring_config(ch, list(kb_roots), "low", mcp, "test", None, **kw)
    return (ch / "config.toml").read_text()


def _agents_md(tmp_path, name="authoring", **kw) -> str:
    d = tmp_path / name
    d.mkdir(exist_ok=True)
    codex_agents_md.write_agents_md(d, **kw)
    return (d / "AGENTS.md").read_text(encoding="utf-8")


# ===== 偽 codex の共通部品 =====

_PY = "#!/usr/bin/env python3\n"
_DOC = "4期/02_設計/01_基本設計/税計算仕様書.md"
_DOC2 = "4期/01_標準/消費税法.md"


def _emit(obj) -> str:
    return f"print({json.dumps(json.dumps(obj))})\n"


def _msg(text: str, id: str = "1") -> str:
    return _emit({"type": "item.completed", "item": {"id": id, "type": "agent_message", "text": text}})


def _mcp_call(tool: str, args: dict, id: str = "t1", status: str = "completed", **extra) -> str:
    return _emit({"type": "item.completed", "item": {
        "id": id, "type": "mcp_tool_call", "tool": tool, "status": status, "arguments": args, **extra}})


def _install_codex(tmp_path, monkeypatch, body: str, *, sandbox: str | None = None):
    """偽 codex を PATH 先頭に置き、users dir を tmp に向け、出力スキーマを無効化（平文応答）する。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    exe = bin_dir / "codex"
    write_fake(exe, body)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("SHERPA_USERS_DIR", str(tmp_path / "users"))
    monkeypatch.setenv("SHERPA_CODEX_OUTPUT_SCHEMA", "0")
    if sandbox is not None:
        monkeypatch.setenv("SHERPA_CODEX_SANDBOX", sandbox)


def _ctx(uid: str, make_sources=None, lens: str = "qa", message: str = "消費税率について教えて", scope_meta=None, **kw):
    return A.Ctx(
        message=message, world="v1",
        route=lambda msg: {"lens": lens, "input": msg, "reason": "test", "confident": True},
        scope_meta=scope_meta or {"world": "v1", "scope_paths": [], "source": "all"}, uid=uid, make_sources=make_sources, **kw)


def _result_env(events: list) -> dict:
    results = [e for e in events if isinstance(e, dict) and e.get("type") == "_result"]
    assert len(results) == 1, f"_result が1件でない: {events!r}"
    return results[0]["env"]


def _run_fake(tmp_path, monkeypatch, body: str, uid: str, *, lens="qa", make_sources=None,
              sandbox=None, prov=None):
    """偽 codex で 1 ターン実行して (events, env) を返す。"""
    _install_codex(tmp_path, monkeypatch, body, sandbox=sandbox)
    events = list((prov or A.CodexProvider()).run(_ctx(uid, make_sources, lens)))
    return events, _result_env(events)


def _make_sources(docs):
    return [{"doc_id": d, "download_url": f"/documents/download?world=v1&rel={d}"} for d in docs]


_ARGV_LOG_CODEX = (
    _PY + "import pathlib, sys\n"
    "pathlib.Path(r'{log}').open('a', encoding='utf-8').write(repr(sys.argv[1:]) + chr(10))\n"
    + _msg("確認しました。", "m0")
    + _emit({"type": "turn.completed", "usage": {"input_tokens": 1, "cached_input_tokens": 0,
                                                 "output_tokens": 1, "reasoning_output_tokens": 0}}))


def _argv_calls(log) -> list:
    return [eval(line) for line in log.read_text().splitlines() if line.strip()]


def _facts_snippet(rows: list, **kw) -> str:
    """呼び出しの記録へ事実つきの行を書く偽 codex 断片（子の道具のサーバーの代わり）。サンドボックスありは codex_home の中、なしは `.tmp/` の中。"""
    return _call_facts_fake.snippet(rows, **kw)
