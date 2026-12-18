#!/usr/bin/env python3
"""確かめ用の DB の操作。sherpa-api の利用者で、/etc/sherpa/sherpa.env を読んだ環境から動かす。

使い方:
  db_tool.py prepare <接続先の URL> <利用者 ID>   全体設定（偽の接続先・偽のモデル）と確かめ用の管理者（頭脳は Codex）を書く。パスワードは標準入力の 1 行目
  db_tool.py heartbeat <pid>                      回答のワーカーの心拍の表に、その pid の行があるか（行の状態と版を出す）
  db_tool.py kill-lock <pid>                      その pid の回答のワーカーの生死の lock を持つ接続を DB の側から切る
"""
from __future__ import annotations

import sys
from pathlib import Path

APP = Path("/opt/sherpa/Sherpa")
sys.path.insert(0, str(APP))

FAKE_MODEL = "fake-deployment"
FAKE_KEY = "linux-systemd-check-dummy-key"


def _prepare(base_url: str, uid: str) -> int:
    password = sys.stdin.readline().rstrip("\n")
    from sherpa import auth, store
    from sherpa.store import db
    from sherpa.store import users as store_users
    db.init_schema()
    store.set_system_settings(None, {
        "cloud_provider": "openai", "openai_endpoint_kind": "custom", "openai_base_url": base_url,
        "openai_auth_header": "bearer", "openai_api_version": "", "openai_api_key": FAKE_KEY,
        "model_catalog": {"codex": {"codex": {"allowed": [FAKE_MODEL], "default": FAKE_MODEL}}},
        "codex_worker_model": FAKE_MODEL,
    }, secret_keys=frozenset({"openai_api_key"}))
    store_users.create_user(uid, display_name=uid, password_hash=auth.hash_password(password), role="admin",
                            must_change_password=False)
    store.update_settings(uid, agent="codex")
    print("prepared")
    return 0


def _row(pid: int) -> dict | None:
    from sherpa.store import workers
    return next((r for r in workers.list_live("answer") if r.get("pid") == pid), None)


def _heartbeat(pid: int) -> int:
    row = _row(pid)
    if row is None:
        print("none")
        return 1
    print(f"pid={row['pid']} state={row['state']} version={row['app_version']}")
    return 0


def _kill_lock(pid: int) -> int:
    import psycopg

    from sherpa.store import db, workers
    row = _row(pid)
    if row is None:
        print("no heartbeat row")
        return 1
    key = workers._lock_key(row["worker_id"]) & 0xFFFFFFFFFFFFFFFF
    with psycopg.connect(db._dsn(), autocommit=True) as c:
        got = c.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory' AND granted "
            "AND classid::bigint = %s AND objid::bigint = %s AND objsubid = 1",
            (key >> 32, key & 0xFFFFFFFF)).fetchall()
    print(f"terminated={sum(1 for r in got if r[0])}")
    return 0 if got else 1


def main() -> int:
    cmd = sys.argv[1]
    if cmd == "prepare":
        return _prepare(sys.argv[2], sys.argv[3])
    if cmd == "heartbeat":
        return _heartbeat(int(sys.argv[2]))
    if cmd == "kill-lock":
        return _kill_lock(int(sys.argv[2]))
    raise SystemExit(f"unknown command: {cmd}")


if __name__ == "__main__":
    sys.exit(main())
