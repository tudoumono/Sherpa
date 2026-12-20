"""起動時の処理の出力の固定のケース（孤児の掃除・期限切れの掃除・定期の掃除・補完のスレッド）。名前は架空のものだけ。"""
from __future__ import annotations

from _startup_golden import CREATED_AT, DAY, NOW
from _startup_golden_cases import _fn, settings

EXPIRED_SQL = "FROM personal_workspace_files f JOIN users u"
CLAIM_SQL = "UPDATE personal_workspace_files p SET status='expired'"
NO_LIVE_SQL = "SELECT 1 FROM personal_workspace_files WHERE user_id = %s AND rel_path = %s"
LIVE_SQL = "SELECT rel_path FROM personal_workspace_files WHERE user_id=%s"
USER_SQL = "SELECT uid, email, display_name, role, status, must_change_password FROM users WHERE uid=%s"
LOCK_SQL = "SELECT pg_advisory_lock(%s)"
ANN_SQL = "DELETE FROM announcements WHERE expire_at IS NOT NULL"
AUDIT_INSERT_SQL = "INSERT INTO audit_log"

_F = "users/{u}/workspace/files/{n}"


def _row(fid: int, uid: str, rel: str, original: str | None = None) -> dict:
    return {"id": fid, "user_id": uid, "rel_path": rel,
            "original_path": original or f"$BASE/users/{uid}/workspace/files/{rel}"}


def _by_param(index: int, table: dict, default=()):
    """引数 `index` 番目の値で応答を選ぶ規則の応答（表に無ければ `default`）。"""
    def respond(q, p):
        v = table.get(p[index], default)
        return list(v) if not isinstance(v, dict) else v
    return respond


def _user(uid: str, status: str = "active") -> dict:
    return {"uid": uid, "email": None, "display_name": uid, "role": "user", "status": status, "must_change_password": False}


_SESSION_DB = [
    ["SELECT pg_advisory_xact_lock", []],
    ["FROM conversations WHERE id=", [{"user_id": "u-alpha", "resumable": False}]],
    ["FROM chat_turn_runs", []],
]
_OLD = NOW - 40 * DAY
_NEW = NOW - 1 * DAY
_ANN = {"id": 7, "author_uid": "admin", "title": "fake notice", "body": "b", "category": "maintenance", "pinned": False,
        "published": True, "publish_at": CREATED_AT, "expire_at": CREATED_AT, "created_at": CREATED_AT,
        "updated_at": CREATED_AT}

CASES: dict[str, dict] = {
    # ── 孤児の掃除のスレッド
    "reconcile_test_db_isolated": {"env": {"SHERPA_TEST_DB_ISOLATED": "1"}, "calls": [_fn("_reconcile_orphans")]},
    "reconcile_registry_down": {"db": "down", "calls": [_fn("_reconcile_orphans")]},
    "reconcile_raises": {"faults": {"sherpa.reconcile.reconcile_derivatives": "raise"}, "calls": [_fn("_reconcile_orphans")]},
    # ── 期限切れの個人ファイル
    "sweep_ws_db_down": {"db": "down", "calls": [_fn("_sweep_expired_workspace")]},
    "sweep_ws_nothing": {"calls": [_fn("_sweep_expired_workspace")]},
    "sweep_ws_mixed": {
        "files": {_F.format(u="u-alpha", n="a.txt"): "A", _F.format(u="u-alpha", n="b.txt"): "B",
                  _F.format(u="u-alpha", n="c.txt"): "C", _F.format(u="u-beta", n="d.txt"): "D",
                  "outside/e.txt": "E", _F.format(u="u-beta", n="g.txt"): "G"},
        "symlinks": {_F.format(u="u-beta", n="f.txt"): "$BASE/outside/e.txt"},
        "db": [[EXPIRED_SQL, [_row(1, "u-alpha", "a.txt"), _row(2, "u-alpha", "b.txt"), _row(3, "u-alpha", "c.txt"),
                              _row(4, "u-beta", "d.txt"), _row(5, "u-beta", "f.txt"),
                              _row(6, "u-beta", "e.txt", "$BASE/outside/e.txt"), _row(8, "u-beta", "missing.txt"),
                              _row(9, "u-beta", "g.txt")]],
               [CLAIM_SQL, _by_param(0, {1: [{"id": 1}], 2: {"raise": "op"}, 4: [{"id": 4}], 5: [{"id": 5}],
                                         6: [{"id": 6}], 8: [{"id": 8}], 9: [{"id": 9}]})],
               [NO_LIVE_SQL, _by_param(1, {"d.txt": [{"?column?": 1}]})],
               [LOCK_SQL, {"seq": [[], [], [], [], [], {"raise": "lock"}]}]],
        "calls": [_fn("_sweep_expired_workspace")]},
    "sweep_ws_only_skips": {
        "db": [[EXPIRED_SQL, [_row(3, "u-alpha", "c.txt")]]], "calls": [_fn("_sweep_expired_workspace")]},
    "sweep_ws_malformed_row": {"db": [[EXPIRED_SQL, [{"id": 1, "user_id": "u-alpha"}]]],
                               "calls": [_fn("_sweep_expired_workspace")]},
    # ── 孤児の個人ファイル
    "gc_no_users_dir": {"calls": [_fn("_gc_orphan_workspace_files")]},
    "gc_mixed": {
        "dirs": ["users/u-nows", "users/u-nofiles/workspace", "outside/ws/files"],
        "files": {"users/a-file": "x", _F.format(u="u-alpha", n="keep.txt"): "K", _F.format(u="u-alpha", n="orphan.txt"): "O",
                  _F.format(u="u-alpha", n="reup.txt"): "R", _F.format(u="u-alpha", n="gone.txt"): "G",
                  _F.format(u="u-alpha", n="late.txt"): "L", _F.format(u="u-alpha", n="sub/inner.txt"): "S",
                  _F.format(u="u-alpha", n="boom.txt"): "B",
                  _F.format(u="u-down", n="x.txt"): "X", _F.format(u="u-none", n="x.txt"): "X",
                  _F.format(u="u-off", n="x.txt"): "X", _F.format(u="u-nolive", n="x.txt"): "X",
                  "outside/target.txt": "T", "outside/ws/files/z.txt": "Z"},
        "symlinks": {"users/u-link": "$BASE/outside", "users/u-wslink/workspace": "$BASE/outside/ws",
                     _F.format(u="u-alpha", n="link.txt"): "$BASE/outside/target.txt"},
        "db": [[USER_SQL, _by_param(0, {"u-alpha": [_user("u-alpha")], "u-none": [], "u-off": [_user("u-off", "disabled")],
                                        "u-nolive": [_user("u-nolive")], "u-down": {"raise": "op"}})],
               [LIVE_SQL, _by_param(0, {"u-alpha": [{"rel_path": "keep.txt"}], "u-nolive": {"raise": "op"}})],
               [NO_LIVE_SQL, _by_param(1, {"reup.txt": [{"?column?": 1}]})],
               [LOCK_SQL, {"seq": [{"raise": "lock"}, []]}]],
        "calls": [_fn("_gc_orphan_workspace_files")]},
    "gc_user_rechecks": {
        "files": {_F.format(u="u-alpha", n="a.txt"): "A", _F.format(u="u-alpha", n="b.txt"): "B",
                  _F.format(u="u-alpha", n="c.txt"): "C", _F.format(u="u-alpha", n="d.txt"): "D"},
        "db": [[USER_SQL, {"seq": [[_user("u-alpha")], {"raise": "op"}, [_user("u-alpha", "disabled")], [],
                                   [_user("u-alpha")]]}]],
        "calls": [_fn("_gc_orphan_workspace_files")]},
    # ── Codex の会話のセッション
    "codex_sessions_settings_down": {"db": "down", "calls": [_fn("_sweep_expired_codex_sessions")]},
    "codex_sessions_unlimited": {"db": [settings({"codex_session_retention_days": 0})],
                                 "calls": [_fn("_sweep_expired_codex_sessions")]},
    "codex_sessions_no_users_dir": {"db": [settings({})], "calls": [_fn("_sweep_expired_codex_sessions")]},
    "codex_sessions_mixed": {
        "dirs": ["users/u-alpha/workspace/.codex-sessions/1", "users/u-alpha/workspace/.codex-sessions/4",
                 "users/u-alpha/workspace/.codex-sessions/3", "users/u-alpha/workspace/.codex-sessions/1/rollouts",
                 "users/u-beta/workspace", "outside/sessions/c-x", "users/u-gamma/workspace", "users/u-delta"],
        "files": {"users/u-alpha/workspace/.codex-sessions/1/rollouts/r.jsonl": "r",
                  "users/u-alpha/workspace/.codex-sessions/stray.txt": "s", "users/plain-file": "p"},
        "symlinks": {"users/u-alpha/workspace/.codex-sessions/c-link": "$BASE/outside/sessions/c-x",
                     "users/u-beta/workspace/.codex-sessions": "$BASE/outside/sessions",
                     "users/u-link": "$BASE/outside", "users/u-delta/workspace": "$BASE/outside/delta-ws"},
        "mtimes": {"users/u-alpha/workspace/.codex-sessions/1": _OLD,
                   "users/u-alpha/workspace/.codex-sessions/4": _NEW,
                   "users/u-alpha/workspace/.codex-sessions/3": NOW - 30 * DAY},
        "db": [settings({}), *_SESSION_DB], "calls": [_fn("_sweep_expired_codex_sessions")]},
    "codex_sessions_custom_days": {
        "dirs": ["users/u-alpha/workspace/.codex-sessions/2"],
        "mtimes": {"users/u-alpha/workspace/.codex-sessions/2": NOW - 3 * DAY},
        "db": [settings({"codex_session_retention_days": 2}), *_SESSION_DB], "calls": [_fn("_sweep_expired_codex_sessions")]},
    "codex_sessions_escape": {
        "dirs": ["outside/real/.codex-sessions/c-x", "users/u-esc"],
        "symlinks": {"users/u-esc/workspace": "$BASE/outside/real"},
        "db": [settings({})], "calls": [_fn("_sweep_expired_codex_sessions")]},
    "codex_sessions_remove_fails": {
        "dirs": ["users/u-alpha/workspace/.codex-sessions/1/inner"],
        "mtimes": {"users/u-alpha/workspace/.codex-sessions/1": _OLD},
        "chmod": {"users/u-alpha/workspace/.codex-sessions": 0o555},
        "db": [settings({"codex_session_retention_days": "bad"}), *_SESSION_DB], "calls": [_fn("_sweep_expired_codex_sessions")]},
    # ── お知らせ
    "announcements_db_down": {"db": "down", "calls": [_fn("_sweep_expired_announcements")]},
    "announcements_none": {"calls": [_fn("_sweep_expired_announcements")]},
    "announcements_deleted": {
        "db": [[ANN_SQL, [_ANN, dict(_ANN, id=8, title="second", publish_at=None, expire_at=None)]],
               [AUDIT_INSERT_SQL, {"seq": [{"raise": "op"}]}]],
        "calls": [_fn("_sweep_expired_announcements")]},
    "announcements_audited": {"db": [[ANN_SQL, [_ANN]]], "calls": [_fn("_sweep_expired_announcements")]},
    # ── まとめた掃除
    "maintenance_all_down": {"db": "down", "calls": [_fn("_run_workspace_maintenance")]},
    "maintenance_each_raises": {
        "dirs": ["users/u-alpha"], "chmod": {"users": 0o000},
        "db": [settings({}), [EXPIRED_SQL, [{"id": 1, "user_id": "u-alpha"}]], [ANN_SQL, [{"title": "no id"}]]],
        "calls": [_fn("_run_workspace_maintenance")]},
    "maintenance_on_startup_none": {"db": "down", "calls": [_fn("_sweep_expired_on_startup")]},
    "maintenance_on_startup_stopped": {"calls": [_fn("_sweep_expired_on_startup", {"$stop": {"is_set": True}})]},
    "maintenance_on_startup_running": {"db": "down", "calls": [_fn("_sweep_expired_on_startup", {"$stop": {"is_set": False}})]},
    "maintenance_loop_twice": {"db": "down", "calls": [_fn("_start_workspace_maintenance_loop", {"$stop": {"spins": 2}})]},
    "maintenance_loop_stops": {"calls": [_fn("_start_workspace_maintenance_loop", {"$stop": {"spins": 0}})]},
    # ── 回答の数値の補完
    "backfill_db_down": {"db": "down", "calls": [_fn("_backfill_turn_metrics_on_startup")]},
    "backfill_nothing": {"calls": [_fn("_backfill_turn_metrics_on_startup")]},
}
