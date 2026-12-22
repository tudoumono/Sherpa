"""更新前の新規受付と、受付済みの仕事が終わるまでの待機。"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from contextlib import contextmanager

import psycopg

from .store._db_connections import _connect

_NS = 0x534C4F55
_GATE = 1
_EXTERNAL = 2
_PUBLICATION_NS = 0x534C5055
_MESSAGE = "更新待機中のため、新しい依頼の受付を停止しています。"


class UpdateWaiting(RuntimeError):
    """更新待機中の新規依頼。"""


def check_admission(c):
    """予約が確定するまで共有ロックを保つ。受付済みの仕事の取得・完了には使わない。"""
    if not c.execute("SELECT pg_try_advisory_xact_lock_shared(%s,%s) AS ok",
                     (_NS, _GATE)).fetchone()["ok"]:
        raise UpdateWaiting(_MESSAGE)


def ensure_accepting():
    with _connect() as c:
        check_admission(c)


@contextmanager
def synchronous_work(*, publication=None):
    """キューに残らない外部APIと公開処理も、実行中だけ専用接続で数える。"""
    with _connect(connect_timeout=5) as c:
        with c.transaction():
            check_admission(c)
            if publication is None:
                c.execute("SELECT pg_advisory_lock_shared(%s,%s)", (_NS, _EXTERNAL))
            else:
                c.execute("SELECT pg_advisory_lock_shared(%s,hashtext(%s))", (_PUBLICATION_NS, publication))
        yield


_NAMESPACE = """FROM pg_locks l
    WHERE l.locktype='advisory' AND l.database=(SELECT oid FROM pg_database WHERE datname=current_database())
      AND l.granted AND l.objsubid=2 AND l.classid=%s"""
_LOCKS = _NAMESPACE + " AND l.objid=%s"


def counts(c):
    chat, slots = "0", ""
    if c.execute("SELECT to_regclass('public.chat_turn_runs') IS NOT NULL AS present").fetchone()["present"]:
        chat = "(SELECT count(*) FROM public.chat_turn_runs WHERE status IN ('queued','running'))"
    if c.execute("SELECT to_regclass('public.codex_job_slots') IS NOT NULL AS present").fetchone()["present"]:
        slots = "OR EXISTS (SELECT 1 FROM public.codex_job_slots s WHERE s.job_id=j.id)"
    return c.execute(f"""
        SELECT {chat} AS chat,
          (SELECT count(*) FROM public.codex_jobs j WHERE status IN ('queued','running') {slots})
          + (SELECT count(*) {_LOCKS}) AS external,
          (SELECT count(*) FROM public.ingest_runs WHERE status IN ('queued','extracting'))
          + (SELECT count(*) {_NAMESPACE}
             AND NOT EXISTS (SELECT 1 FROM public.ingest_runs r
                             WHERE r.status='extracting' AND hashtext(r.version)::oid=l.objid)) AS ingest
    """, (_NS, _EXTERNAL, _PUBLICATION_NS)).fetchone()


def status(admin):
    with _connect(connect_timeout=3, options="-c statement_timeout=2000") as c:
        row = c.execute(f"""
            SELECT application_name, extract(epoch FROM clock_timestamp()-backend_start)::int AS elapsed
              FROM pg_stat_activity WHERE pid IN (SELECT l.pid {_LOCKS} AND mode='ExclusiveLock')
        """, (_NS, _GATE)).fetchone()
        if not row or not admin:
            return {"waiting": bool(row)}
        action = "restart" if row["application_name"] == "slouch-restart" else "stop"
        return {"waiting": True, **counts(c), "elapsed": max(0, row["elapsed"]), "action": action}


def wait(c, action):
    verb = "再起動" if action == "restart" else "停止"
    total = 4 if action == "restart" else 3
    print(f"[1/{total}] 新規受付を停止しました（チャット・外部API・取り込み）", flush=True)
    start = time.monotonic()
    previous = None
    last = -60
    tty = sys.stdout.isatty()
    while True:
        jobs = counts(c)
        if not any(jobs.values()):
            if tty and previous:
                print()
            print(f"[2/{total}] 待機完了　未完了の処理はありません。", flush=True)
            return
        elapsed = int(time.monotonic() - start)
        if previous is None:
            print(f"全件完了後に{verb}します。待機時間の上限なし。待機中の Ctrl+C で中止し受付を再開します。")
        if tty or previous != jobs or elapsed - last >= 60:
            print(f"[2/{total}] 完了待ち　チャット {jobs['chat']}件　外部API {jobs['external']}件　"
                  f"取り込み {jobs['ingest']}件　経過 {elapsed//60:02}:{elapsed%60:02}",
                  end="\033[K\r" if tty else "\n", flush=True)
            previous, last = jobs, elapsed
        time.sleep(2)


def main():
    action = "restart" if os.getenv("SLOUCH_ACTION") == "restart" else "stop"
    stopping = False
    try:
        with _connect(autocommit=True, connect_timeout=5, application_name="slouch-" + action,
                      options="-c statement_timeout=5000") as c:
            if not c.execute("SELECT pg_try_advisory_lock(%s,%s) AS ok", (_NS, 0)).fetchone()["ok"]:
                print("別の端末で停止または再起動を実行中です。", file=sys.stderr)
                return 1
            c.execute("SELECT pg_advisory_lock(%s,%s)", (_NS, _GATE))
            wait(c, action)
            stopping = True
            print("[3/4] 再起動のため停止中" if action == "restart" else "[3/3] 停止中", flush=True)
            return subprocess.call(["bash", "scripts/stop.sh"], env={**os.environ, "SLOUCH_DRAINED": "1"})
    except KeyboardInterrupt:
        print("\n停止処理を中断しました。make status で確認してください。" if stopping else
              "\n更新待機を中止し、受付制限を解除しました。", file=sys.stderr)
        return 130
    except psycopg.Error:
        print("処理状況を確認できないため停止を中止しました。PostgreSQL の接続と稼働状況を確認してください。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
