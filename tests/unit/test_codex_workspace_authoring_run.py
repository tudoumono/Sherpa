"""Codex の作業領域・起動と停止。"""
from __future__ import annotations

import dataclasses
import inspect
import logging
import os
import pathlib
import stat
import subprocess
import threading
import time

import pytest
from _codex_workspace_authoring import (
    _ARGV_LOG_CODEX,
    _PY,
    _argv_calls,
    _codex_cli_present,
    _ctx,
    _install_codex,
    _msg,
    _result_env,
    _unit_compat_env,
)

from sherpa import agents as A
from sherpa import codex_agents_md
from sherpa.providers.codex import process as PROC
from sherpa.providers.codex import sandbox as SB

# ===== _run_authoring の直読可否・配線 =====

def test_run_authoring_uses_direct_read_ok_for_prompt_and_disables_on_enum_failure(tmp_path, monkeypatch):
    """秘匿列挙が成功すれば prompt に直読許可・profile に KB root の read が入り、失敗（RuntimeError）なら
    direct_read_roots=[] で config が書かれ prompt に「直接読み取りは使えない」が入る（両者を食い違わせない）。"""
    log = tmp_path / "argv.log"
    body = (_PY + "import json, pathlib, sys\n"
            "_prompt = sys.stdin.read() if sys.argv[-1:] == ['-'] else (sys.argv[-1] if sys.argv[1:] else '')\n"
            f"pathlib.Path(r'{log}').open('a', encoding='utf-8').write(_prompt + chr(10) + '---' + chr(10))\n"
            + _msg("ok"))
    _install_codex(tmp_path, monkeypatch, body)
    orig = SB._write_codex_authoring_config
    captured: list = []

    def _capture(*args, **kwargs):
        captured.append(kwargs)
        return orig(*args, **kwargs)

    monkeypatch.setattr(SB, "_write_codex_authoring_config", _capture)
    list(A.CodexProvider().run(_ctx("direct-read-ok-u1")))
    assert captured[-1].get("direct_read_roots") not in (None, [])
    assert any("原本は直接読んでよい" in p for p in log.read_text(encoding="utf-8").split("---\n") if p.strip())

    log.write_text("")
    enum_calls: list = []

    def _enum_fails(*a, **k):
        enum_calls.append(a)
        raise RuntimeError("sensitive_enum_failed:boom")

    monkeypatch.setattr(SB, "_enumerate_sensitive", _enum_fails)
    list(A.CodexProvider().run(_ctx("direct-read-fail-u1")))
    assert len(enum_calls) == 1
    assert captured[-1].get("direct_read_roots") == []
    assert any("今回は原本の直接読み取りは使えない" in p for p in log.read_text(encoding="utf-8").split("---\n") if p.strip())


def test_authoring_symlink_rejected_fail_closed(tmp_path):
    """workspace/authoring・workspace 自体が symlink、不正 uid（パス注入）は fail-closed（None）で Codex を起動しない。"""
    ud = tmp_path / "users"
    (ud / "ok" / "workspace").mkdir(parents=True)
    assert SB._safe_workspace_authoring(ud, "ok") is not None
    evil = tmp_path / "evil"
    evil.mkdir()
    (ud / "bad" / "workspace").mkdir(parents=True)
    (ud / "bad" / "workspace" / "authoring").symlink_to(evil)
    assert SB._safe_workspace_authoring(ud, "bad") is None
    (ud / "bad2").mkdir()
    (ud / "bad2" / "workspace").symlink_to(evil)
    assert SB._safe_workspace_authoring(ud, "bad2") is None
    assert SB._safe_workspace_authoring(ud, "../etc") is None
    assert SB._safe_workspace_authoring(ud, "a/b") is None


def test_codex_sessions_home_symlink_rejected_fail_closed(tmp_path):
    """会話ごとの永続 CODEX_HOME（`.codex-sessions/{cid}`）も symlink・不正 cid を拒否する。"""
    ud = tmp_path / "users"
    (ud / "ok" / "workspace").mkdir(parents=True)
    home = SB._safe_codex_sessions_home(ud, "ok", 42)
    assert home is not None and home.is_dir()
    assert home == ud / "ok" / "workspace" / ".codex-sessions" / "42"
    assert SB._safe_codex_sessions_home(ud, "ok", 42) == home    # 毎ターン再利用
    evil = tmp_path / "evil"
    evil.mkdir()
    (ud / "bad1" / "workspace" / ".codex-sessions").mkdir(parents=True)
    (ud / "bad1" / "workspace" / ".codex-sessions" / "1").symlink_to(evil)
    assert SB._safe_codex_sessions_home(ud, "bad1", 1) is None
    (ud / "bad2" / "workspace").mkdir(parents=True)
    (ud / "bad2" / "workspace" / ".codex-sessions").symlink_to(evil)
    assert SB._safe_codex_sessions_home(ud, "bad2", 1) is None
    assert SB._safe_codex_sessions_home(ud, "ok", "../../etc") is None
    assert SB._safe_codex_sessions_home(ud, "ok", None) is None


# ===== 実行ごとの作業領域（run dir）とその後始末 =====

def test_safe_run_authoring_creates_distinct_dirs_and_fails_closed(tmp_path):
    ud = tmp_path / "users"
    (ud / "u1" / "workspace").mkdir(parents=True)
    r1, r2 = SB._safe_run_authoring(ud, "u1"), SB._safe_run_authoring(ud, "u1")
    assert r1 is not None and r2 is not None and r1 != r2
    for r in (r1, r2):
        assert r.is_dir() and r.name.startswith("run-")
        assert r.parent == ud / "u1" / "workspace" / "authoring"
        assert r.resolve().relative_to((ud / "u1" / "workspace").resolve()) == pathlib.Path("authoring") / r.name

    assert SB._safe_run_authoring(ud, "../etc") is None
    assert SB._safe_run_authoring(ud, "a/b") is None
    (ud / "bad" / "workspace").mkdir(parents=True)
    evil = tmp_path / "evil"
    evil.mkdir()
    (ud / "bad" / "workspace" / "authoring").symlink_to(evil)
    assert SB._safe_run_authoring(ud, "bad") is None
    assert not list(evil.iterdir())


def test_safe_run_authoring_sweeps_stale_run_dirs_but_keeps_fresh_ones(tmp_path):
    """24 時間より古い run-* だけ best-effort で掃除する。新しいもの・symlink（と指す先）は残す。"""
    ud = tmp_path / "users"
    authoring = ud / "u1" / "workspace" / "authoring"
    authoring.mkdir(parents=True)
    stale = authoring / "run-deadbeef0000"
    stale.mkdir()
    (stale / "leftover.txt").write_text("crashed run leftover", encoding="utf-8")
    old_time = time.time() - SB._RUN_DIR_TTL_SECONDS - 3600
    os.utime(stale, (old_time, old_time))
    fresh = authoring / "run-cafebabe0000"
    fresh.mkdir()
    link_target = tmp_path / "evil-link-target"
    link_target.mkdir()
    link = authoring / "run-symlinked00000"
    link.symlink_to(link_target)
    os.utime(link, (old_time, old_time), follow_symlinks=False)

    new_run = SB._safe_run_authoring(ud, "u1")

    assert new_run is not None and new_run.is_dir()
    assert not stale.exists()
    assert fresh.is_dir()
    assert link.is_symlink() and link_target.is_dir()


def test_safe_run_authoring_keeps_active_run_dir_even_when_mtime_is_stale(tmp_path):
    """稼働中として登録された run dir は mtime が期限切れでも掃除対象から外れ、解放後の次回スイープで掃除される。"""
    ud = tmp_path / "users"
    (ud / "u1" / "workspace").mkdir(parents=True)
    active = SB._safe_run_authoring(ud, "u1")
    assert active is not None
    old_time = time.time() - SB._RUN_DIR_TTL_SECONDS - 3600
    os.utime(active, (old_time, old_time))
    another = SB._safe_run_authoring(ud, "u1")
    assert another is not None and another != active
    assert active.is_dir()
    SB._release_active_run_dir(active)
    assert SB._safe_run_authoring(ud, "u1") is not None
    assert not active.exists()


def test_chmod_if_not_symlink_never_follows_symlinks(tmp_path):
    target = tmp_path / "target-file"
    target.write_text("x", encoding="utf-8")
    os.chmod(target, 0o644)
    link = tmp_path / "link-to-file"
    link.symlink_to(target)
    SB._chmod_if_not_symlink(str(link))
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o644


def test_remove_dir_best_effort_does_not_chmod_symlink_targets(tmp_path):
    """後始末は symlink のリンク先（run dir 外）の権限を変えず、書込不可ディレクトリ配下でも run dir を削除できる。"""
    run_dir = tmp_path / "run-abc123456789"
    locked = run_dir / "locked"
    locked.mkdir(parents=True)
    evil_target = tmp_path / "external-target"
    evil_target.mkdir()
    os.chmod(evil_target, 0o755)
    (locked / "evil").symlink_to(evil_target)
    os.chmod(locked, 0o500)
    SB._remove_dir_best_effort(run_dir)
    assert stat.S_IMODE(os.stat(evil_target).st_mode) == 0o755
    assert not run_dir.exists()


def test_remove_dir_best_effort_does_not_chmod_hardlinked_files(tmp_path):
    """ファイルには chmod しない（run dir 外のファイルとのハードリンクで外側の権限を変えてしまうため）。"""
    run_dir = tmp_path / "run-hardlink0000001"
    locked = run_dir / "locked"
    locked.mkdir(parents=True)
    external = tmp_path / "external-shared-file.txt"
    external.write_text("shared content", encoding="utf-8")
    os.chmod(external, 0o644)
    os.link(str(external), str(locked / "hardlinked.txt"))
    os.chmod(locked, 0o500)
    SB._remove_dir_best_effort(run_dir)
    assert stat.S_IMODE(os.stat(external).st_mode) == 0o644
    assert not run_dir.exists()


def test_cleanup_stale_run_dirs_recovers_permission_restricted_leftover(tmp_path):
    ud = tmp_path / "users"
    authoring = ud / "u1" / "workspace" / "authoring"
    authoring.mkdir(parents=True)
    stale = authoring / "run-permlocked0000"
    locked_sub = stale / "locked"
    locked_sub.mkdir(parents=True)
    (locked_sub / "leftover.txt").write_text("crashed run leftover", encoding="utf-8")
    os.chmod(locked_sub, 0o500)
    old_time = time.time() - SB._RUN_DIR_TTL_SECONDS - 3600
    os.utime(stale, (old_time, old_time))
    assert SB._safe_run_authoring(ud, "u1") is not None
    assert not stale.exists()


def test_cleanup_stale_run_dirs_stat_failure_is_logged_without_leaking_path(monkeypatch, tmp_path, caplog):
    """staleness 判定の stat 失敗は掃除対象から外し、警告に絶対パス・例外文字列を出さず型と errno だけを記録する。"""
    authoring = tmp_path / "users" / "u1" / "workspace" / "authoring"
    authoring.mkdir(parents=True)
    target = authoring / "run-statfail0000"
    target.mkdir()
    orig_stat = pathlib.Path.stat
    calls: dict = {}

    def _boom_stat(self, *a, **kw):
        # 掃除対象フィルタ（is_symlink/is_dir は内部で stat を呼ぶ）ぶんは通し、mtime 取得（3 回目）だけ失敗させる
        if self.name == "run-statfail0000":
            calls[self.name] = calls.get(self.name, 0) + 1
            if calls[self.name] >= 3:
                raise OSError(13, "Permission denied", str(self))
        return orig_stat(self, *a, **kw)

    monkeypatch.setattr(pathlib.Path, "stat", _boom_stat)
    with caplog.at_level(logging.WARNING, logger="sherpa"):
        SB._cleanup_stale_run_dirs(authoring)
    monkeypatch.undo()

    matched = [r for r in caplog.records if "stale codex run dir cleanup failed" in r.message]
    assert matched
    for r in matched:
        assert str(tmp_path) not in r.message
        assert "Permission denied" not in r.message
        assert "type=PermissionError" in r.message and "errno=13" in r.message
    assert target.exists()


def test_restore_removable_permissions_recovers_when_root_itself_is_mode_000(tmp_path):
    run_dir = tmp_path / "run-rootlocked0000"
    child = run_dir / "child"
    child.mkdir(parents=True)
    (child / "leftover.txt").write_text("crashed run leftover", encoding="utf-8")
    os.chmod(child, 0o000)
    os.chmod(run_dir, 0o000)
    SB._remove_dir_best_effort(run_dir)
    assert not run_dir.exists()


# ===== multi_agent フラグ・窓・停止監視 =====

@pytest.mark.parametrize("sandbox", [None, "0"])
def test_codex_run_argv_multi_agent_flag(tmp_path, monkeypatch, sandbox):
    """サンドボックスの有無に関わらず `agents.enabled=false`・`features.multi_agent=false` を明示し、AGENTS.md へ役割の指定を渡さない。"""
    log = tmp_path / "argv.log"
    captured: dict = {}
    orig_write = codex_agents_md.write_agents_md

    def _spy(authoring, **kw):
        captured.update(kw)
        return orig_write(authoring, **kw)

    monkeypatch.setattr(codex_agents_md, "write_agents_md", _spy)
    _install_codex(tmp_path, monkeypatch, _ARGV_LOG_CODEX.replace("{log}", str(log)), sandbox=sandbox)
    events = list(A.CodexProvider().run(_ctx("multi-agent-argv-u1")))
    calls = _argv_calls(log)
    assert len(calls) == 1
    assert "features.multi_agent=true" not in calls[0] and {"features.multi_agent=false", "agents.enabled=false", "analytics.enabled=false"} <= set(calls[0])
    assert "multi_agent" not in captured and "review_rounds" not in captured
    assert _result_env(events)["codex_result"] is True


@pytest.mark.parametrize("model", [None, "gpt-4.1"])
def test_codex_run_argv_does_not_pass_model_context_window(tmp_path, monkeypatch, caplog, model):
    """モデルの文脈窓は Codex CLI 任せ: argv に model_context_window を渡さず、codex.log 開始行は window=none。"""
    log = tmp_path / "argv.log"
    _install_codex(tmp_path, monkeypatch, _ARGV_LOG_CODEX.replace("{log}", str(log)))
    with caplog.at_level(logging.INFO, logger="sherpa.codex"):
        list((A.CodexProvider(model=model) if model else A.CodexProvider()).run(_ctx("window-none-u1")))
    calls = _argv_calls(log)
    assert len(calls) == 1
    assert not any(str(a).startswith("model_context_window=") for a in calls[0])
    start = [r.message for r in caplog.records if r.name == "sherpa.codex" and "start conv=" in r.message]
    assert start and "window_cli=none" in start[0] and "window_source=none" in start[0]


def test_spawn_stop_watcher_kills_promptly_and_exits_on_natural_finish():
    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        ev = threading.Event()
        PROC._spawn_stop_watcher(proc, ev, threading.Lock(), {"done": False})
        time.sleep(0.2)
        assert proc.poll() is None
        t0 = time.time()
        ev.set()
        proc.wait(timeout=3)
        assert time.time() - t0 < 3
        assert proc.returncode not in (None, 0)
    finally:
        if proc.poll() is None:
            proc.kill()
    # waitid のない OS では本体の finally が回収完了を通知する。
    proc2 = subprocess.Popen(["true"], start_new_session=True)
    lock, reaped = threading.Lock(), {"done": False}
    t = PROC._spawn_stop_watcher(proc2, threading.Event(), lock, reaped)
    with lock:
        proc2.wait(timeout=3)
        if not hasattr(os, "waitid"):
            reaped["done"] = True
    t.join(timeout=2)
    assert not t.is_alive()


def test_ctx_fields_and_compat_mode_uid_admin():
    fields = {f.name: f for f in dataclasses.fields(A.Ctx)}
    assert fields["uid"].default == "admin"
    assert fields["stop_event"].default is None
    from sherpa import auth, chat_service
    assert auth.auth_disabled()
    assert "uid=user_id" in inspect.getsource(chat_service._build_turn_ctx)


def test_office_libs_importable():
    """python-docx / python-pptx / openpyxl が import できる（Feature A の依存）。未インストールなら skip。"""
    missing = []
    for mod, label in (("docx", "python-docx"), ("pptx", "python-pptx"), ("openpyxl", "openpyxl")):
        try:
            __import__(mod)
        except ImportError:
            missing.append(label)
    if missing:
        pytest.skip(f"Office ライブラリ未インストール: {missing}")
