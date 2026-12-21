"""運用向けの容量確認。本文・利用者名・パスは出力しない。"""
from __future__ import annotations

import argparse
import json
import os
import re
import stat
import time
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

import psycopg

from sherpa import log_files, log_maintenance, log_setup
from sherpa.log_settings import DEFAULTS, effective


def safe_dir(path: Path) -> bool:
    return all(p.name != ".." and not p.is_symlink() for p in (*reversed(path.parents), path))


def expired_session(path: Path, cutoff: float) -> bool:
    return bool(re.fullmatch(r"[1-9][0-9]{0,18}", path.name) and safe_dir(path)
                and path.is_dir() and path.stat().st_mtime <= cutoff)


@contextmanager
def session_guard(uid, cid, *, lock=False, connection=None):
    """清掃中は受付・会話更新と直列化する。確認時はロックを取らない。"""
    from sherpa.store import chat_runs, db

    if lock:
        with db._connect() as conn:
            chat_runs._lock_admission(conn)
            row = conn.execute("SELECT user_id, codex_session_id IS NOT NULL AS resumable "
                               "FROM conversations WHERE id=%s FOR UPDATE", (cid,)).fetchone()
            yield _protection(conn, row, uid, cid)
    else:
        row = connection.execute("SELECT user_id, codex_session_id IS NOT NULL AS resumable "
                                 "FROM conversations WHERE id=%s", (cid,)).fetchone()
        yield _protection(connection, row, uid, cid)


def _protection(conn, row, uid, cid):
    from sherpa.store import chat_runs

    if not row or row["user_id"] != uid:
        return "所有者不明"
    if chat_runs.has_unfinished_of_conversation(conn, cid):
        return "実行中・待機中"
    return "再開可能" if row["resumable"] else None


class Inventory:
    def __init__(self):
        self.groups = defaultdict(lambda: defaultdict(lambda: {"count": 0, "files": 0, "bytes": 0}))
        self.skipped = defaultdict(int)
        self.now = time.time()

    def entries(self, root):
        try:
            if not safe_dir(root):
                self.skipped["リンク・不正な経路"] += 1
                return
            for path in root.iterdir():
                try:
                    info = path.lstat()
                except OSError:
                    self.skipped["読取失敗"] += 1
                    continue
                if stat.S_ISDIR(info.st_mode):
                    yield path, info, True
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    yield path, info, False
                else:
                    self.skipped["リンク・特殊ファイル"] += 1
        except FileNotFoundError:
            return
        except OSError:
            self.skipped["読取失敗"] += 1

    def tree(self, group, reason, root):
        row = self.groups[group][reason]
        row["count"] += 1
        pending = [root]
        while pending:
            for path, info, directory in self.entries(pending.pop()):
                if directory:
                    pending.append(path)
                else:
                    row["files"] += 1
                    row["bytes"] += info.st_size

    def sessions(self, workspace, days, conn):
        for path, info, directory in self.entries(workspace / ".codex-sessions"):
            if not directory:
                continue
            if days is None:
                reason = "設定不明"
            elif not days:
                reason = "無期限"
            elif info.st_mtime > self.now - days * 86400:
                reason = "期限内"
            elif not expired_session(path, self.now - days * 86400):
                reason = "会話番号不正・経路不明"
            else:
                try:
                    with session_guard(workspace.parent.name, int(path.name), connection=conn) as guard:
                        reason = guard or "削除候補"
                except (psycopg.Error, OSError, ValueError, OverflowError):
                    reason = "会話状態不明"
            self.tree("会話", reason, path)

    def temporary(self, workspace, ttl):
        for path, _, directory in self.entries(workspace):
            if directory and path.name.startswith(".codexhome-"):
                self.tree("一時ホーム", "終了時に回収・稼働不明", path)
        for path, info, directory in self.entries(workspace / "authoring"):
            if directory and path.name.startswith("run-"):
                reason = "期限超過・稼働不明" if self.now - info.st_mtime > ttl else "期限内"
                self.tree("一時作業", reason, path)

    def caches(self, root):
        for world, _, directory in self.entries(root):
            if not directory:
                continue
            if world.name == ".publication-b" and root.name != ".publication-b":
                self.caches(world)
                continue
            for path, _, subdir in self.entries(world):
                if subdir and path.name in {"semantic", "_legacy_cache", "_conv_cache"}:
                    self.tree(path.name, "公開・待機・構築用に保護", path)

    def logs(self, root, policy):
        records = {p: info for p, info, directory in self.entries(root)
                   if not directory and (p.suffix == ".log" or log_files.family(p))}
        managed = {p: info for p, info in records.items() if log_files.family(p)}
        reasons = log_maintenance.plan(managed, policy, self.now) if policy else {}
        for path, info in records.items():
            if path not in managed:
                reason = "管理外"
            elif path in reasons:
                reason = f"削除候補（{reasons[path]}）"
            elif path.name in log_files.MANAGED:
                reason = "現行"
            else:
                reason = "保持範囲内" if policy else "設定不明"
            row = self.groups["ログ"][reason]
            row["count"] += 1
            row["files"] += 1
            row["bytes"] += info.st_size


def _log_policy(conn):
    if conn is None:
        return None
    try:
        rows = conn.execute("SELECT key, value FROM system_settings WHERE key = ANY(%s)", (list(DEFAULTS),))
        return effective({r["key"]: r["value"] for r in rows})
    except psycopg.Error:
        return None


@contextmanager
def snapshot():
    from sherpa.routers.extras import settings_view
    from sherpa.store import db

    try:
        conn = db._connect(connect_timeout=3, autocommit=True,
                           options="-c default_transaction_read_only=on -c statement_timeout=3000")
    except (psycopg.Error, OSError, ValueError, OverflowError):
        yield None, None
        return
    with conn:
        try:
            key = "codex_session_retention_days"
            row = conn.execute("SELECT value FROM system_settings WHERE key=%s", (key,)).fetchone()
            days = settings_view.effective_codex_session_retention_days({key: row["value"]} if row else {})
        except (psycopg.Error, OSError, ValueError, OverflowError):
            days = None
        yield days, conn


def report(users, derived, run, days, conn):
    from sherpa.providers.codex.sandbox import _RUN_DIR_TTL_SECONDS

    inv = Inventory()
    for user, _, directory in inv.entries(users):
        if directory:
            inv.sessions(user / "workspace", days, conn)
            inv.temporary(user / "workspace", _RUN_DIR_TTL_SECONDS)
    inv.caches(derived)
    policy = _log_policy(conn)
    inv.logs(run, policy)
    total = candidates = 0
    for reasons in inv.groups.values():
        for reason, row in reasons.items():
            total += row["bytes"]
            if reason.startswith("削除候補"):
                candidates += row["bytes"]
    return {
        "total_bytes": total,
        "candidate_bytes": candidates,
        "dry_run": True,
        "session_days": days,
        "run_seconds": _RUN_DIR_TTL_SECONDS,
        "log_policy": policy,
        "log_rotation_bytes": policy["log_max_mb"] * log_files.MIB if policy else None,
        "log_total_bytes_limit": policy["log_total_mb"] * log_files.MIB if policy else None,
        "ログ": "削除候補は現在の容量での見積もり。点検時に圧縮してから再判定。設定不明なら削除しません。",
        "対象外": "原本・個人ファイル・監査・利用実績DB。キャッシュは日数で削除しない",
        "容量": "通常ファイルの論理バイト。リンクを除く。会話日数は0で無期限、nullで設定不明",
        "groups": inv.groups,
        "skipped": inv.skipped,
    }


def main():
    parser = argparse.ArgumentParser(description="保存状況を確認します。削除は行いません。"
                                     "サーバーと同じDB・保存先の環境変数を指定してください。")
    parser.add_argument("--dry-run", action="store_true", help="確認のみ（既定）")
    parser.parse_args()
    from sherpa.runtime_deps import _USERS_DIR

    derived = Path(os.environ.get("SHERPA_DERIVED_DIR") or "data/derived")
    with snapshot() as (days, conn):
        result = report(_USERS_DIR.absolute(), derived.absolute(), log_setup.run_dir(), days, conn)
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
