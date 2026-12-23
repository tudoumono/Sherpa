"""更新前の新規受付の停止と、途中で切ると失われる仕事の完了待ち。

再開できる取り込みと順番待ちの取り込みは待たない。停止処理が区切りで止め、次の起動で続ける。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import psycopg

from .store._db_connections import _connect

_NS = 0x534C4F55
_GATE = 1
_EXTERNAL = 2
_PUBLICATION_NS = 0x534C5055
_STALLED_SEC = 600
_MESSAGE = "更新待機中のため、新しい依頼の受付を停止しています。"


class UpdateWaiting(RuntimeError):
    """更新待機中の新規依頼。"""


def accepting(c) -> bool:
    """受付中か。受付中ならトランザクションの終わりまで共有ロックを保ち、その間の待機開始を待たせる。"""
    return c.execute("SELECT pg_try_advisory_xact_lock_shared(%s,%s) AS ok", (_NS, _GATE)).fetchone()["ok"]


def check_admission(c):
    """予約が確定するまで共有ロックを保つ。受付済みのチャットと外部APIの取得・完了には使わない。"""
    if not accepting(c):
        raise UpdateWaiting(_MESSAGE)


def ensure_accepting():
    with _connect() as c:
        check_admission(c)


@contextmanager
def synchronous_work(*, publication=None):
    """キューに残らない外部API・公開処理・グラフの再構築・原本の再照合も、実行中だけ専用接続で数える。"""
    with _connect(connect_timeout=5) as c:
        with c.transaction():
            check_admission(c)
            if publication is None:
                c.execute("SELECT pg_advisory_lock_shared(%s,%s)", (_NS, _EXTERNAL))
            else:
                c.execute("SELECT pg_advisory_lock_shared(%s,hashtext(%s))", (_PUBLICATION_NS, publication))
        yield


def hold_queue(c):
    """順番待ちの行を接続の終わりまで押さえ、待機中かを確かめない前の版のワーカーにも拾わせない（拾う側は押さえた行を飛ばす）。"""
    c.execute("BEGIN")
    c.execute("SELECT id FROM public.ingest_runs WHERE status='queued' FOR UPDATE")


_NAMESPACE = """FROM pg_locks l
    WHERE l.locktype='advisory' AND l.database=(SELECT oid FROM pg_database WHERE datname=current_database())
      AND l.granted AND l.objsubid=2 AND l.classid=%s"""
_LOCKS = _NAMESPACE + " AND l.objid=%s"


def counts(c):
    """完了を待つ仕事の件数。`ingest` は自動で再開できない取り込みだけを数える（持ち主の居ない回は進まないので数えない）。"""
    from .ingest.resume import RESUMABLE_OPS
    from .store.replace_rows import RUN_NS
    chat, slots = "0", ""
    if c.execute("SELECT to_regclass('public.chat_turn_runs') IS NOT NULL AS present").fetchone()["present"]:
        chat = "(SELECT count(*) FROM public.chat_turn_runs WHERE status IN ('queued','running'))"
    if c.execute("SELECT to_regclass('public.codex_job_slots') IS NOT NULL AS present").fetchone()["present"]:
        slots = "OR EXISTS (SELECT 1 FROM public.codex_job_slots s WHERE s.job_id=j.id)"
    return c.execute(f"""
        SELECT {chat} AS chat,
          (SELECT count(*) FROM public.codex_jobs j WHERE status IN ('queued','running') {slots})
          + (SELECT count(*) {_LOCKS}) AS external,
          (SELECT count(DISTINCT l.objid) {_NAMESPACE}) AS maintenance,
          (SELECT count(*) FROM public.ingest_runs r WHERE r.status='extracting'
             AND (r.claimed_by IS NULL OR COALESCE(r.op,'') <> ALL(%s))
             AND (r.claimed_by IS NULL OR EXISTS (SELECT 1 {_NAMESPACE} AND l.objid::bigint=r.id))
             AND NOT EXISTS (SELECT 1 {_NAMESPACE} AND hashtext(r.version)::oid=l.objid)) AS ingest
    """, (_NS, _EXTERNAL, _PUBLICATION_NS, sorted(RESUMABLE_OPS), RUN_NS, _PUBLICATION_NS)).fetchone()


def deferred(c):
    """待たずに再起動後へ引き継ぐ取り込みの件数（`counts` の対象を除く実行中と、順番待ち）。"""
    from .ingest.resume import RESUMABLE_OPS
    return c.execute("""
        SELECT count(*) FILTER (WHERE status='extracting' AND claimed_by IS NOT NULL AND op = ANY(%s)) AS resuming,
               count(*) FILTER (WHERE status='queued') AS queued
          FROM public.ingest_runs WHERE status IN ('queued','extracting')
    """, (sorted(RESUMABLE_OPS),)).fetchone()


def _auto_resume():
    from .ingest.resume import enabled
    return enabled()


def _carried(later, after):
    """待たない取り込みの行き先。自動再開を止めた環境では、中断分に手動の再開が要る。"""
    auto = _auto_resume()
    total = later["queued"] + (later["resuming"] if auto else 0)
    lines = [f"{after}に続ける取り込み {total}件（順番待ち {later['queued']}件）"] if total else []
    if later["resuming"] and not auto:
        lines.append(f"中断する取り込み {later['resuming']}件は自動では再開しません。{after}に「登録フォルダ」の「資料を取り込む」を押してください。")
    return lines


def _waiter_name(action):
    """停止側が読んだ設定を、起動時の設定のまま動く Web にも接続名で伝える。"""
    return f"slouch-{action}" + ("" if _auto_resume() else "-manual")


_SCHEDULE = Path(__file__).resolve().parents[1] / "data/run/upgrade-schedule.json"


def _scheduled_notice(path: Path, now: float) -> dict[str, str]:
    """再起動の15分前から、サーバーの予定時刻だけを知らせる。"""
    try:
        if not path.is_file():
            return {}
        schedule = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(schedule, dict) or schedule.get("state") != "pending" or schedule.get("restart") is not True:
        return {}
    when = schedule.get("when")
    if type(when) not in (int, float) or not now < when <= now + 900:
        return {}
    return {"scheduled_time": time.strftime("%H:%M", time.localtime(when))}


def status(admin):
    with _connect(connect_timeout=3, options="-c statement_timeout=2000") as c:
        row = c.execute(f"""
            SELECT application_name, extract(epoch FROM clock_timestamp()-backend_start)::int AS elapsed
              FROM pg_stat_activity WHERE pid IN (SELECT l.pid {_LOCKS} AND mode='ExclusiveLock')
        """, (_NS, _GATE)).fetchone()
        if not row:
            return {"waiting": False, **_scheduled_notice(_SCHEDULE, time.time())}
        if not admin:
            return {"waiting": True}
        action = "restart" if row["application_name"].startswith("slouch-restart") else "stop"
        return {"waiting": True, **counts(c), **deferred(c), "auto_resume": not row["application_name"].endswith("-manual"),
                "elapsed": max(0, row["elapsed"]), "action": action}


def _force_command(action):
    return f"FORCE=1 make {action}"


_LABELS = {"chat": "チャット", "external": "外部API", "maintenance": "グラフ再構築・原本再照合・公開", "ingest": "再開できない取り込み"}


def _describe(jobs):
    return "　".join(f"{label} {jobs[key]}件" for key, label in _LABELS.items() if jobs[key])


def wait(c, action):
    verb = "再起動" if action == "restart" else "停止"
    after = "再起動後" if action == "restart" else "次の起動後"
    total = 4 if action == "restart" else 3
    print(f"[1/{total}] 新規受付を停止しました（チャット・外部API・取り込み）", flush=True)
    start = moved = time.monotonic()
    previous = None
    last = -60
    tty = sys.stdout.isatty()
    while True:
        jobs, later = counts(c), deferred(c)
        if not any(jobs.values()):
            if tty and previous:
                print()
            print(f"[2/{total}] 待機完了　待つ必要のある処理はありません。", flush=True)
            print(*_carried(later, after), sep="\n", end="\n" if any(later.values()) else "", flush=True)
            return
        now = time.monotonic()
        elapsed = int(now - start)
        if previous is None:
            print(f"次の処理が終わると{verb}します。待機時間の上限なし。取り込みは待たずに区切りで止めます。\n"
                  f"待機中の Ctrl+C で中止し受付を再開します。急ぐときは中止してから {_force_command(action)}"
                  "（実行中の回答などは失われます）。", *_carried(later, after), sep="\n", flush=True)
        changed = previous != jobs
        if changed:
            moved = now
        if tty or changed or elapsed - last >= 60:
            print(f"[2/{total}] 完了待ち　{_describe(jobs)}　経過 {elapsed//60:02}:{elapsed%60:02}",
                  end="\033[K\r" if tty else "\n", flush=True)
            previous, last = jobs, elapsed
        if now - moved >= _STALLED_SEC:
            moved = now
            print(("\n" if tty else "") + f"残りの件数が {_STALLED_SEC // 60} 分変わっていません。別の端末で make status を実行し、"
                  "アプリと回答のワーカーが動いているか確認してください。", flush=True)
        time.sleep(2)


def main():
    action = "restart" if os.getenv("SLOUCH_ACTION") == "restart" else "stop"
    stopping = False
    try:
        with _connect(autocommit=True, connect_timeout=5, application_name=_waiter_name(action),
                      options="-c statement_timeout=5000") as c:
            if not c.execute("SELECT pg_try_advisory_lock(%s,%s) AS ok", (_NS, 0)).fetchone()["ok"]:
                print("別の端末で停止または再起動を実行中です。", file=sys.stderr)
                return 1
            c.execute("SELECT pg_advisory_lock(%s,%s)", (_NS, _GATE))
            hold_queue(c)
            wait(c, action)
            stopping = True
            print("[3/4] 再起動のため停止中" if action == "restart" else "[3/3] 停止中", flush=True)
            code = subprocess.call(["bash", "scripts/stop.sh"], env={**os.environ, "SLOUCH_DRAINED": "1"})
            c.close()   # PostgreSQL も止まっているので、確定を送らずに閉じる
            return code
    except KeyboardInterrupt:
        print("\n停止処理を中断しました。make status で確認し、止まったものは make start で起動してください。" if stopping else
              "\n更新待機を中止し、受付制限を解除しました。", file=sys.stderr)
        return 130
    except psycopg.Error:
        print("処理状況を確認できないため停止を中止しました。PostgreSQL の接続と稼働状況を確認してください。\n"
              f"確認できないまま止めるときは {_force_command(action)}（実行中の回答などは失われます）。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
