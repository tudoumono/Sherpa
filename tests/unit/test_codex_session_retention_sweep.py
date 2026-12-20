"""R1b（会話継続・Codex ネイティブ resume・決定5）: `api._sweep_expired_codex_sessions` の単体テスト。

会話ごとの Codex resume セッション実体（`workspace/.codex-sessions/{cid}`）を、admin 設定
`codex_session_retention_days`（system_settings・未設定は既定30日・明示的な0だけ無制限・
決定2026-09-19＝初期構成の既定）に従って掃除する背景処理。
既存の workspace TTL sweep（`_sweep_expired_workspace`/`_gc_orphan_workspace_files`）と同じ
「安全に自動」思想（DB/設定不達なら何もしない・symlink は触らない・base-confined）を検証する。

`_USERS_DIR` は `sherpa.api` モジュール属性を直接 monkeypatch する（tests/api の conftest が
固定する共有の実 SHERPA_USERS_DIR とは独立に、本ファイルは per-test tmp_path で完全隔離する）。
DB は使わない（`store.get_system_settings` を monkeypatch）。
"""
from __future__ import annotations

import os
import time
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

from sherpa import api  # noqa: E402
from sherpa import store  # noqa: E402


@pytest.fixture(autouse=True)
def session_db(monkeypatch):
    from sherpa.store import db

    conn = MagicMock()

    def execute(sql, params):
        cursor = MagicMock()
        row = None
        if "FROM conversations" in sql:
            row = {"user_id": "u2" if params[0] == 2 else "u1", "resumable": params[0] == 4}
        if "FROM chat_turn_runs" in sql and params[0] == 5:
            row = {"active": True}
        cursor.fetchone.return_value = row
        return cursor

    conn.execute.side_effect = execute
    monkeypatch.setattr(db, "_connect", lambda **kw: nullcontext(conn))
    return conn


def _mk_session_dir(users_dir: Path, uid: str, cid: str, age_days: float | None = None) -> Path:
    """`users_dir/uid/workspace/.codex-sessions/cid` を作り、中に config.toml 相当のダミーを置く。
    `age_days` を指定するとディレクトリの mtime をその日数だけ過去にずらす（None なら「今」のまま）。"""
    d = users_dir / uid / "workspace" / ".codex-sessions" / cid
    d.mkdir(parents=True)
    (d / "sessions_marker.jsonl").write_text("dummy\n")
    if age_days is not None:
        past = time.time() - age_days * 86400
        os.utime(d, (past, past))
    return d


def test_sweep_uses_default_retention_when_unset(tmp_path, monkeypatch):
    """初期構成の既定（決定2026-09-19）: `codex_session_retention_days` 未設定は既定30日へ倒れる
    ため、30日を超えたセッションは削除され、内側のセッションは残る。"""
    users_dir = tmp_path / "users"
    old = _mk_session_dir(users_dir, "u1", "1", age_days=365)
    fresh = _mk_session_dir(users_dir, "u1", "3", age_days=1)
    monkeypatch.setattr(api, "_USERS_DIR", users_dir)
    monkeypatch.setattr(store, "get_system_settings", lambda: {})

    result = api._sweep_expired_codex_sessions()

    assert result["deleted"] == 1 and result.get("failed", 0) == 0
    assert not old.exists(), "既定30日を超えたセッションが削除されていない"
    assert fresh.is_dir(), "既定30日以内のセッションが誤って削除された"


def test_sweep_skips_when_retention_explicitly_zero(tmp_path, monkeypatch):
    users_dir = tmp_path / "users"
    d = _mk_session_dir(users_dir, "u1", "1", age_days=365)
    monkeypatch.setattr(api, "_USERS_DIR", users_dir)
    monkeypatch.setattr(store, "get_system_settings", lambda: {"codex_session_retention_days": 0})

    result = api._sweep_expired_codex_sessions()

    assert result == {"skipped": "unlimited"}
    assert d.is_dir()


def test_sweep_deletes_directories_older_than_retention(tmp_path, monkeypatch):
    users_dir = tmp_path / "users"
    old = _mk_session_dir(users_dir, "u1", "1", age_days=10)
    fresh = _mk_session_dir(users_dir, "u1", "3", age_days=0.01)
    monkeypatch.setattr(api, "_USERS_DIR", users_dir)
    monkeypatch.setattr(store, "get_system_settings", lambda: {"codex_session_retention_days": 7})

    result = api._sweep_expired_codex_sessions()

    assert result["deleted"] == 1 and result.get("failed", 0) == 0
    assert not old.exists(), "保持期間（7日）を超えたセッションが削除されていない"
    assert fresh.is_dir(), "保持期間内のセッションが誤って削除された"


def test_sweep_deletes_child_thread_rollout_under_same_session_dir(tmp_path, monkeypatch):
    """DEPTH-2 S3b（受け入れ条件(5)）: `spawn_agent` した子スレッドの rollout も、親と同じ
    `{cid}/sessions/**/*.jsonl` 配下に書かれる——`{cid}` ディレクトリ丸ごとの `rmtree` は
    個別の回収コードなしで子の分も一括で消す。"""
    users_dir = tmp_path / "users"
    d = _mk_session_dir(users_dir, "u1", "1", age_days=10)
    sessions = d / "sessions" / "2026" / "01" / "01"
    sessions.mkdir(parents=True)
    parent_rollout = sessions / "rollout-PARENT.jsonl"
    child_rollout = sessions / "rollout-CHILD-1.jsonl"
    parent_rollout.write_text('{"payload": {"id": "PARENT"}}\n')
    child_rollout.write_text('{"payload": {"id": "CHILD-1", "parent_thread_id": "PARENT"}}\n')
    # sweep はディレクトリ自体の mtime しか見ない（`_mk_session_dir` の docstring 参照）——配下に
    # ファイルを追加すると `d` 自身の mtime が「今」に更新されてしまうため、age_days=10 を作り直す。
    past = time.time() - 10 * 86400
    os.utime(d, (past, past))
    monkeypatch.setattr(api, "_USERS_DIR", users_dir)
    monkeypatch.setattr(store, "get_system_settings", lambda: {"codex_session_retention_days": 7})

    result = api._sweep_expired_codex_sessions()

    assert result["deleted"] == 1 and result.get("failed", 0) == 0
    assert not d.exists()
    assert not parent_rollout.exists() and not child_rollout.exists(), \
        "子スレッドの rollout が保持日数の掃除対象から漏れている"


def test_sweep_across_multiple_users(tmp_path, monkeypatch):
    users_dir = tmp_path / "users"
    old_u1 = _mk_session_dir(users_dir, "u1", "1", age_days=10)
    old_u2 = _mk_session_dir(users_dir, "u2", "2", age_days=10)
    fresh_u2 = _mk_session_dir(users_dir, "u2", "3", age_days=0)
    monkeypatch.setattr(api, "_USERS_DIR", users_dir)
    monkeypatch.setattr(store, "get_system_settings", lambda: {"codex_session_retention_days": 1})

    result = api._sweep_expired_codex_sessions()

    assert result["deleted"] == 2
    assert not old_u1.exists() and not old_u2.exists()
    assert fresh_u2.is_dir()


def test_sweep_settings_unreachable_is_fail_safe(tmp_path, monkeypatch):
    users_dir = tmp_path / "users"
    d = _mk_session_dir(users_dir, "u1", "1", age_days=365)
    monkeypatch.setattr(api, "_USERS_DIR", users_dir)

    def _boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(store, "get_system_settings", _boom)

    result = api._sweep_expired_codex_sessions()

    assert result == {"skipped": "settings_unreachable"}
    assert d.is_dir(), "設定取得不可時に削除してしまった（fail-safe 崩れ）"


def test_sweep_no_users_dir_is_fail_safe(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_USERS_DIR", tmp_path / "does-not-exist")
    monkeypatch.setattr(store, "get_system_settings", lambda: {"codex_session_retention_days": 1})

    result = api._sweep_expired_codex_sessions()

    assert result == {"skipped": "no_users_dir"}


def test_sweep_does_not_descend_into_symlinked_sessions_root(tmp_path, monkeypatch):
    """`.codex-sessions` 自体が symlink なら中身を見ずスキップする（封じ込め崩壊防止）。"""
    users_dir = tmp_path / "users"
    real_target = tmp_path / "elsewhere" / ".codex-sessions"
    real_target.mkdir(parents=True)
    old_outside = real_target / "victim"
    old_outside.mkdir()
    past = time.time() - 10 * 86400
    os.utime(old_outside, (past, past))

    (users_dir / "u1" / "workspace").mkdir(parents=True)
    (users_dir / "u1" / "workspace" / ".codex-sessions").symlink_to(real_target)
    monkeypatch.setattr(api, "_USERS_DIR", users_dir)
    monkeypatch.setattr(store, "get_system_settings", lambda: {"codex_session_retention_days": 1})

    result = api._sweep_expired_codex_sessions()

    assert result == {"deleted": 0, "failed": 0}
    assert old_outside.is_dir(), "symlink 経由で外部ディレクトリの中身まで削除してしまった"


def test_sweep_does_not_delete_symlinked_conversation_dir(tmp_path, monkeypatch):
    """`.codex-sessions/{cid}` 個々が symlink の場合は削除しない（is_symlink 事前チェック）。"""
    users_dir = tmp_path / "users"
    real_target = tmp_path / "elsewhere" / "real-conv"
    real_target.mkdir(parents=True)
    past = time.time() - 10 * 86400
    os.utime(real_target, (past, past))

    sessions_root = users_dir / "u1" / "workspace" / ".codex-sessions"
    sessions_root.mkdir(parents=True)
    (sessions_root / "linked-conv").symlink_to(real_target)
    monkeypatch.setattr(api, "_USERS_DIR", users_dir)
    monkeypatch.setattr(store, "get_system_settings", lambda: {"codex_session_retention_days": 1})

    result = api._sweep_expired_codex_sessions()

    assert result == {"deleted": 0, "failed": 0}
    assert real_target.is_dir(), "symlink セッションディレクトリの指す先が削除されてしまった"
    assert (sessions_root / "linked-conv").is_symlink(), "symlink 自体が消えている"


def test_sweep_is_wired_into_workspace_maintenance(monkeypatch):
    """`_run_workspace_maintenance`（起動時／定期ポーリング共通）が本 sweep も呼ぶことを確認する。"""
    called = []
    monkeypatch.setattr(api, "_sweep_expired_codex_sessions", lambda: called.append(True))
    monkeypatch.setattr(api, "_sweep_expired_workspace", lambda: {"skipped": "test"})
    monkeypatch.setattr(api, "_gc_orphan_workspace_files", lambda: {"skipped": "test"})
    monkeypatch.setattr(api, "_sweep_expired_announcements", lambda: {"skipped": "test"})

    api._run_workspace_maintenance()

    assert called == [True], "_run_workspace_maintenance が codex session sweep を呼んでいない"


def test_sweep_error_in_maintenance_does_not_abort_other_sweeps(monkeypatch):
    """R1b sweep が例外を投げても、他の maintenance（workspace/gc/announcements）は実行される（best-effort）。"""
    called = []
    monkeypatch.setattr(api, "_sweep_expired_workspace", lambda: called.append("ws"))
    monkeypatch.setattr(api, "_gc_orphan_workspace_files", lambda: called.append("gc"))
    monkeypatch.setattr(api, "_sweep_expired_announcements", lambda: called.append("ann"))

    def _boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(api, "_sweep_expired_codex_sessions", _boom)

    api._run_workspace_maintenance()   # 例外を外へ漏らさない

    assert called == ["ws", "gc", "ann"]


def test_report_and_sweep_protect_sessions(tmp_path, monkeypatch, session_db):
    from sherpa import retention

    users = tmp_path / "users"
    paths = [_mk_session_dir(users, "u1", cid, 31) for cid in ("1", "2", "4", "5", "stray")]
    ws = users / "u1" / "workspace"
    (ws / "files").mkdir()
    (ws / "files" / "private").write_bytes(b"private")
    (ws / ".codex-sessions" / "6").symlink_to(ws / "files")
    (users / "u3").mkdir()
    (users / "u3" / "workspace").symlink_to(ws)
    args = users, tmp_path / "derived", tmp_path / "run"
    result = retention.report(*args, 30, session_db)
    assert result["dry_run"] and all(p.exists() for p in paths)
    assert set(result["groups"]["会話"]) == {"削除候補", "会話番号不正・経路不明", "実行中・待機中", "再開可能", "所有者不明"}
    assert result["groups"]["会話"]["削除候補"] == {"count": 1, "files": 1, "bytes": 6}
    assert not any("FOR UPDATE" in call.args[0] or "advisory" in call.args[0]
                   for call in session_db.execute.call_args_list)
    for days, reason in ((0, "無期限"), (None, "設定不明")):
        assert retention.report(*args, days, None)["groups"]["会話"][reason]["count"] == 5

    monkeypatch.setattr(api, "_USERS_DIR", users)
    monkeypatch.setattr(store, "get_system_settings", dict)
    assert api._sweep_expired_codex_sessions()["deleted"] == 1
    assert not paths[0].exists() and all(p.exists() for p in paths[1:])
    assert (ws / "files" / "private").read_bytes() == b"private"


def test_session_lookup_failure_is_not_permission_to_delete(tmp_path, monkeypatch, session_db):
    from sherpa import retention

    users = tmp_path / "users"
    path = _mk_session_dir(users, "u1", "1", 31)
    monkeypatch.setattr(api, "_USERS_DIR", users)
    monkeypatch.setattr(store, "get_system_settings", dict)
    session_db.execute.side_effect = OSError()
    inv = retention.Inventory()
    inv.sessions(path.parent.parent, 30, session_db)
    assert inv.groups["会話"]["会話状態不明"]["count"] == 1
    assert api._sweep_expired_codex_sessions() == {"deleted": 0, "failed": 1}
    assert path.exists()
