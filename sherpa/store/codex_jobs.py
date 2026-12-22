"""Codex ジョブ（外部 API の非同期 Codex 実行）の永続化。読み書きの唯一の窓口。
状態は `queued`/`running`/`completed`/`failed`/`cancelled`/`expired` の6値。`finished_at` から7日（`expires_at`）を過ぎた終端ジョブは `expire_due_jobs()` が `expired` にして質問文・回答・出典・未確認項目を NULL へ消す。
待ち列には上限がある（全体・鍵ごと）。受付時に待ち期限（`queue_deadline`）を保存し、期限を過ぎた `queued` は `failed(error_code='queue_timeout')` で終わらせる。
取り出しは取り出した回答のワーカーの名前を持ち主（`claimed_by`）に書く（終わった後も消さない）。持ち主が空か死んでいる実行中のジョブは `recover_orphaned` が `failed(interrupted)` にする。
設計: docs/design/external-api.md「Codex ジョブ（非同期）」
"""
from __future__ import annotations

import logging
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from psycopg.types.json import Json

from . import chat_runs, outbox
from .db import _connect, _ensure

_log = logging.getLogger(__name__)

RETENTION_DAYS = 7

# 待ち列の上限（受付時に数える）と待ち期限。超える受付は断る
QUEUE_LIMIT_TOTAL = 40
QUEUE_LIMIT_PER_KEY = 10
QUEUE_WAIT_MINUTES = 30
_QUEUE_LOCK = 0x43584A51  # 受付の件数確認と INSERT を直列化する固定 advisory lock key（"CXJQ"）

# 受付前から残る `queued`（期限の列が NULL）は作成時刻から数える
_DEADLINE = "COALESCE(queue_deadline, created_at + make_interval(mins => %d))" % QUEUE_WAIT_MINUTES

# 状態の閉じた語彙（`expired` は遷移元に含めない）。
TERMINAL_STATUSES = ("completed", "failed", "cancelled")


class QueueFull(Exception):
    """待ち列が上限に達していて受け付けられない。`scope` は `total`（全体）か `key`（鍵ごと）。"""

    def __init__(self, scope: str):
        super().__init__(scope)
        self.scope = scope


def _prepare() -> None:
    """終端化の前に、スキーマと配送待ちの表を作っておく（トランザクションの中で別の接続を取らないため）。"""
    _ensure()
    outbox.ensure_table()


@contextmanager
def _terminal_tx():
    """終端化のトランザクション。`(接続, dropped)` を渡し、確定した後で `dropped`（配送待ちが上限で保存できなかった通知）を監査に残す。"""
    dropped: list[tuple[int, dict]] = []
    with _connect() as c:
        yield c, dropped
    from .. import webhooks
    for key_id, payload in dropped:
        webhooks.record_dropped(key_id, payload)


def _notify_terminal(c, dropped: list, rows: list[dict], status: str) -> None:
    """終端化した行のうち `webhook=true` のものの終了通知を、終端化の UPDATE と同じトランザクション（`c`）で配送待ちへ保存する（通知だけが消えない・遷移1回につき高々1回）。
    配送待ちが上限のときは通知だけ `dropped` に積んで終端化は進める。それ以外の失敗は終端化ごと戻す。
    """
    from .. import webhooks
    for r in rows:
        if not r.get("webhook"):
            continue
        payload = webhooks.codex_job_payload(r["id"], status, r["finished_at"], completion=r.get("completion"),
                                             stop_kind=r.get("stop_kind"), error_code=r.get("error_code"))
        try:
            outbox.add_in(c, "webhook", payload, key_id=r["key_id"])
        except outbox.OutboxFull:
            dropped.append((r["key_id"], payload))


def new_job_id() -> str:
    return uuid.uuid4().hex


def insert_job(*, job_id: str, key_id: int, world: str, query: str,
               scope_paths: list[str], depth: str, webhook: bool = False, scope_all: bool = False,
               method_id: str | None = None, method_revision: str | None = None) -> dict:
    """新規ジョブを `queued` で登録し、ジョブ行（`get_job` と同じ形）を返す。
    待ちの件数の確認と INSERT は同じトランザクション（advisory lock で直列化）で行い、上限を超える受付は `QueueFull`。
    """
    from sherpa.update_wait import check_admission
    _ensure()
    with _connect() as c:
        c.execute("SELECT pg_advisory_xact_lock(%s)", (_QUEUE_LOCK,))
        check_admission(c)
        n = c.execute(
            "SELECT count(*) AS total, count(*) FILTER (WHERE key_id=%s) AS mine "
            f"FROM codex_jobs WHERE status='queued' AND {_DEADLINE} >= now()",
            (key_id,)).fetchone()
        if n["total"] >= QUEUE_LIMIT_TOTAL:
            raise QueueFull("total")
        if n["mine"] >= QUEUE_LIMIT_PER_KEY:
            raise QueueFull("key")
        return c.execute(
            "INSERT INTO codex_jobs (id, key_id, world, query, scope_paths, scope_all, depth, status, webhook, "
            "  queue_deadline, method_id, method_revision) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,'queued',%s, now() + make_interval(mins => %s),%s,%s) "
            "RETURNING id, key_id, world, query, scope_paths, scope_all, depth, method_id, method_revision, status, error_code, "
            "  answer, sources, unconfirmed_items, investigation, elapsed_ms, created_at, "
            "  started_at, finished_at, expires_at, completion, stop_kind",
            (job_id, key_id, world, query, scope_paths, scope_all, depth, webhook, QUEUE_WAIT_MINUTES, method_id, method_revision),
        ).fetchone()


def get_job(job_id: str) -> dict | None:
    """ジョブ1件（無ければ None）。`key_id`/`allowed_worlds` の確認は呼び出し側が行う（ここではスコープ判定しない）。"""
    _ensure()
    with _connect() as c:
        return c.execute(
            "SELECT id, key_id, world, query, scope_paths, scope_all, depth, method_id, method_revision, status, error_code, "
            "  answer, sources, unconfirmed_items, investigation, elapsed_ms, created_at, "
            "  started_at, finished_at, expires_at, completion, stop_kind "
            "FROM codex_jobs WHERE id=%s", (job_id,),
        ).fetchone()


_CLAIM_SQL = (
    "UPDATE codex_jobs SET status='running', started_at=now(), claimed_by=%s "
    "WHERE id IN (SELECT id FROM codex_jobs WHERE status='queued' "
    f"  AND {_DEADLINE} >= now() "
    "  ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT %s) "
    "RETURNING id, key_id, world, query, scope_paths, scope_all, depth, method_id, method_revision, status, created_at, "
    "  started_at")


def claim_queued_jobs(limit: int, *, owner: str | None) -> list[dict]:
    """待ちジョブを古い順に最大 `limit` 件 `running`・持ち主 `owner` へ遷移させて返す（`FOR UPDATE SKIP LOCKED`）。`limit<=0` なら何もしない。"""
    if limit <= 0:
        return []
    _ensure()
    with _connect() as c:
        return c.execute(_CLAIM_SQL, (owner, limit)).fetchall()


def claim_queued_jobs_within(max_global: int, *, owner: str | None) -> list[dict]:
    """チャットと合わせた全体の上限の空きの分だけ待ちジョブを取り出し、取り出したジョブごとに実行枠（`codex_job_slots`）を持つ。
    ① チャットの受付と同じ lock ② 全体の数（終わっていないチャットのターン＋実行枠）を数える ③ 全体が 2 枠以上なら対話用に 1 枠残して取り出す ④ 枠の行を足す。
    守ること: 枠は `release_slot` で返す（ジョブの全終了経路・スレッドが起動しなかったとき）。
    """
    _ensure()
    chat_runs._ensure_table()
    with _connect() as c:
        chat_runs._lock_admission(c)
        free = max_global - chat_runs._count_unfinished(c)
        if max_global > 1 and free > 0:
            external = c.execute("SELECT count(*) AS n FROM codex_job_slots").fetchone()["n"]
            free = min(free, max_global - 1 - external)
        if free <= 0:
            return []
        jobs = c.execute(_CLAIM_SQL, (owner, free)).fetchall()
        for job in jobs:
            c.execute("INSERT INTO codex_job_slots (job_id) VALUES (%s) ON CONFLICT DO NOTHING", (job["id"],))
        return jobs


def release_slot(job_id: str) -> None:
    """`claim_queued_jobs_within` が持った実行枠を返す（無ければ何もしない）。"""
    chat_runs._ensure_table()
    with _connect() as c:
        c.execute("DELETE FROM codex_job_slots WHERE job_id=%s", (job_id,))


def fail_unlaunched(owner: str | None, launched: list[str]) -> list[str]:
    """持ち主 `owner` が取り出したのに起動していない（`launched` に無い）ジョブを `failed(interrupted)` にし、その枠を返す。終えた job_id を返す。
    守ること: 取り出しをするスレッドだけが、取り出しの結果が分からなかった回の後に呼ぶ（`launched` は呼ぶ時点で起動を済ませた全部）。
    """
    if owner is None:
        return []
    _prepare()
    chat_runs._ensure_table()
    expires_at = datetime.now(timezone.utc) + timedelta(days=RETENTION_DAYS)
    with _terminal_tx() as (c, dropped):
        failed = c.execute(
            "UPDATE codex_jobs SET status='failed', error_code='interrupted', finished_at=now(), expires_at=%s "
            "WHERE claimed_by=%s AND status='running' AND NOT (id = ANY(%s)) "
            "RETURNING id, key_id, webhook, finished_at",
            (expires_at, owner, list(launched))).fetchall()
        c.execute("DELETE FROM codex_job_slots s USING codex_jobs j "
                  "WHERE s.job_id = j.id AND j.claimed_by=%s AND NOT (j.id = ANY(%s))", (owner, list(launched)))
        _notify_terminal(c, dropped, failed, "failed")
    return [r["id"] for r in failed]


def key_principal(job_id: str) -> dict | None:
    """確保済みジョブの実行直前に鍵の所有者と発行者を読み直す。"""
    with _connect() as c:
        return c.execute(
            "SELECT k.owner_uid, k.created_by FROM codex_jobs j JOIN api_keys k ON k.id=j.key_id "
            "WHERE j.id=%s", (job_id,)).fetchone()


def not_running(job_ids: list[str]) -> list[str]:
    """渡したジョブのうち、状態が `running` でなくなったもの（取消・回収で終わった）。"""
    if not job_ids:
        return []
    _ensure()
    with _connect() as c:
        return [r["id"] for r in c.execute(
            """SELECT j.id FROM codex_jobs j JOIN api_keys k ON k.id=j.key_id
               LEFT JOIN users u ON u.uid=k.owner_uid
               WHERE j.id = ANY(%s) AND (j.status <> 'running' OR k.revoked_at IS NOT NULL
                 OR k.expires_at <= now() OR NOT COALESCE('codex'=ANY(k.permissions), false)
                 OR (k.allowed_worlds IS NOT NULL AND NOT j.world=ANY(k.allowed_worlds))
                 OR (k.owner_uid IS NOT NULL AND u.status IS DISTINCT FROM 'active'))""",
            (list(job_ids),)).fetchall()]


def mark_completed(job_id: str, *, answer: str, sources: list, unconfirmed_items: list,
                   elapsed_ms: int, investigation: dict | None = None,
                   completion: str | None = None, stop_kind: str | None = None) -> None:
    """`investigation`（省略可）: 調査の記録（`trim_to_budget` 済みの `{complete, truncated, manifest, items, coverage}`）。None＝台帳ゲートが走らなかったジョブ。
    `completion`（`complete`/`partial`）と `stop_kind` は回答の完了状態と終了理由。途中までの回答（`partial`）は結果・通知にそのまま出る。
    """
    _prepare()
    expires_at = datetime.now(timezone.utc) + timedelta(days=RETENTION_DAYS)
    with _terminal_tx() as (c, dropped):
        rows = c.execute(
            "UPDATE codex_jobs SET status='completed', answer=%s, sources=%s, "
            "  unconfirmed_items=%s, investigation=%s, elapsed_ms=%s, finished_at=now(), "
            "  expires_at=%s, completion=%s, stop_kind=%s "
            "WHERE id=%s AND status='running' RETURNING id, key_id, webhook, finished_at, completion, stop_kind",
            (answer, Json(sources), Json(unconfirmed_items),
             Json(investigation) if investigation is not None else None,
             elapsed_ms, expires_at, completion, stop_kind, job_id)).fetchall()
        _notify_terminal(c, dropped, rows, "completed")


def mark_failed(job_id: str, *, error_code: str, from_status: str = "running",
                completion: str | None = None, stop_kind: str | None = None) -> None:
    """`error_code` は閉じた語彙（`interrupted`/`timeout`/`codex_failed`/`method_unavailable`）。`from_status`（既定 `running`）を条件にし、終端化済みのジョブは書き換えない。
    `completion`/`stop_kind` は回答側が報告した完了状態と終了理由（省略可）。
    """
    _prepare()
    expires_at = datetime.now(timezone.utc) + timedelta(days=RETENTION_DAYS)
    with _terminal_tx() as (c, dropped):
        rows = c.execute(
            "UPDATE codex_jobs SET status='failed', error_code=%s, finished_at=now(), "
            "  expires_at=%s, completion=%s, stop_kind=%s WHERE id=%s AND status=%s "
            "RETURNING id, key_id, webhook, finished_at, error_code, completion, stop_kind",
            (error_code, expires_at, completion, stop_kind, job_id, from_status)).fetchall()
        _notify_terminal(c, dropped, rows, "failed")


def mark_cancelled(job_id: str, *, from_status: str = "running") -> bool:
    """`from_status`（既定 `running`）の行だけを原子的に `cancelled` へ確定し、実際に遷移させたかを返す。
    False は既に別状態へ進んでいたことを表し、呼び出し側は取消が勝ったかの判定に使う。
    """
    _prepare()
    expires_at = datetime.now(timezone.utc) + timedelta(days=RETENTION_DAYS)
    with _terminal_tx() as (c, dropped):
        row = c.execute(
            "UPDATE codex_jobs SET status='cancelled', finished_at=now(), expires_at=%s "
            "WHERE id=%s AND status=%s RETURNING id, key_id, webhook, finished_at",
            (expires_at, job_id, from_status),
        ).fetchone()
        _notify_terminal(c, dropped, [row] if row else [], "cancelled")
    return row is not None


def cancel_if_queued(job_id: str) -> bool:
    """`queued` のジョブだけを即座に `cancelled` にし、実際に遷移させたかを返す（`running` は呼び出し側がプロセスを止めてから `mark_cancelled`）。"""
    _prepare()
    expires_at = datetime.now(timezone.utc) + timedelta(days=RETENTION_DAYS)
    with _terminal_tx() as (c, dropped):
        row = c.execute(
            "UPDATE codex_jobs SET status='cancelled', finished_at=now(), expires_at=%s "
            "WHERE id=%s AND status='queued' RETURNING id, key_id, webhook, finished_at",
            (expires_at, job_id),
        ).fetchone()
        _notify_terminal(c, dropped, [row] if row else [], "cancelled")
    return row is not None


# 持ち主を確かめる要のあるジョブ（持ち主が空か、持ち主の心拍が `%(beat)s` 秒より古い・止まりかけ）の条件。
_SUSPECT_OWNER_SQL = ("(j.claimed_by IS NULL OR NOT EXISTS (SELECT 1 FROM ingest_workers w "
                      "WHERE w.worker_id = j.claimed_by AND w.state <> 'stopping' "
                      "AND w.beat_at > now() - make_interval(secs => %(beat)s)))")
# 回収の対象になりうるジョブがあるか（実行中のジョブと、枠を持つジョブ）。回収が要るかの軽い問い合わせに足す式。
ORPHAN_CANDIDATES_SQL = (
    f"EXISTS (SELECT 1 FROM codex_jobs j WHERE j.status='running' AND {_SUSPECT_OWNER_SQL}) "
    f"OR EXISTS (SELECT 1 FROM codex_job_slots s JOIN codex_jobs j ON j.id = s.job_id WHERE {_SUSPECT_OWNER_SQL})")


def recover_orphaned() -> list[str]:
    """持ち主が空か死んでいる（`workers.is_dead`）ジョブを回収する。`failed(interrupted)` にした job_id を返す。
    ① 実行中か枠を持つジョブを読む ② 持ち主の生死を確かめる
    ③ 持ち主が空か死んでいる分だけ、1 つのトランザクションで `running` を `failed(interrupted)` にし、枠を返し、終わりの通知を積む。
    守ること: 持ち主が生きているジョブと枠には触らない。
    """
    from . import workers
    _prepare()
    chat_runs._ensure_table()
    with _connect() as c:
        rows = c.execute(
            "SELECT id, claimed_by FROM codex_jobs WHERE status='running' "
            "UNION SELECT j.id, j.claimed_by FROM codex_job_slots s JOIN codex_jobs j ON j.id = s.job_id").fetchall()
    dead: dict[str, bool] = {}
    targets: list[str] = []
    for r in rows:
        owner = r["claimed_by"]
        if owner is not None and owner not in dead:
            dead[owner] = workers.is_dead(owner)
        if owner is None or dead[owner]:
            targets.append(r["id"])
    if not targets:
        return []
    expires_at = datetime.now(timezone.utc) + timedelta(days=RETENTION_DAYS)
    with _terminal_tx() as (c, dropped):
        failed = c.execute(
            "UPDATE codex_jobs SET status='failed', error_code='interrupted', "
            "  finished_at=now(), expires_at=%s WHERE id = ANY(%s) AND status='running' "
            "RETURNING id, key_id, webhook, finished_at",
            (expires_at, targets)).fetchall()
        c.execute("DELETE FROM codex_job_slots WHERE job_id = ANY(%s)", (targets,))
        _notify_terminal(c, dropped, failed, "failed")
    return [r["id"] for r in failed]


def fail_overdue_queued(limit: int = 500) -> int:
    """待ち期限（`queue_deadline`）を過ぎた `queued` を `failed(error_code='queue_timeout')` にし、終了通知を積む。処理件数を返す。"""
    _prepare()
    expires_at = datetime.now(timezone.utc) + timedelta(days=RETENTION_DAYS)
    with _terminal_tx() as (c, dropped):
        rows = c.execute(
            "UPDATE codex_jobs SET status='failed', error_code='queue_timeout', "
            "  finished_at=now(), expires_at=%s "
            f"WHERE id IN (SELECT id FROM codex_jobs WHERE status='queued' AND {_DEADLINE} < now() "
            "  ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT %s) "
            "RETURNING id, key_id, webhook, finished_at",
            (expires_at, limit)).fetchall()
        _notify_terminal(c, dropped, rows, "failed")
    return len(rows)


def fail_if_overdue(job: dict) -> dict:
    """読み取りの時点で待ち期限を過ぎた `queued` なら、原子的に `failed(queue_timeout)` へ移して最新の行を返す。そうでなければ `job` をそのまま返す。"""
    if job["status"] != "queued":
        return job
    _prepare()
    expires_at = datetime.now(timezone.utc) + timedelta(days=RETENTION_DAYS)
    with _terminal_tx() as (c, dropped):
        rows = c.execute(
            "UPDATE codex_jobs SET status='failed', error_code='queue_timeout', "
            "  finished_at=now(), expires_at=%s "
            f"WHERE id=%s AND status='queued' AND {_DEADLINE} < now() "
            "RETURNING id, key_id, webhook, finished_at",
            (expires_at, job["id"])).fetchall()
        _notify_terminal(c, dropped, rows, "failed")
    return get_job(job["id"]) or job


def expire_due_jobs(limit: int = 500) -> int:
    """待ち期限切れの `queued` を `failed` にしたうえで、保存期間（7日）を過ぎた終端ジョブ（completed/failed/cancelled）を `expired` にし、質問文・回答・出典・未確認項目・調査の記録を消す。`expired` にした件数を返す。"""
    fail_overdue_queued(limit)
    with _connect() as c:
        rows = c.execute(
            "UPDATE codex_jobs SET status='expired', query=NULL, answer=NULL, sources=NULL, "
            "  unconfirmed_items=NULL, investigation=NULL "
            "WHERE id IN (SELECT id FROM codex_jobs "
            "  WHERE status IN ('completed','failed','cancelled') AND expires_at < now() "
            "  LIMIT %s) RETURNING id",
            (limit,),
        ).fetchall()
        return len(rows)


def expire_job_if_due(job_id: str, row: dict) -> dict:
    """1件の読み取り時点での期限切れ判定。`row` は `get_job()` の戻り値で、期限超過なら `row["id"]` 自身だけを消去する。期限切れでなければ `row` をそのまま返す。"""
    if row["status"] in TERMINAL_STATUSES and row.get("expires_at") is not None:
        if datetime.now(timezone.utc) >= row["expires_at"]:
            _ensure()
            with _connect() as c:
                fresh = c.execute(
                    "UPDATE codex_jobs SET status='expired', query=NULL, answer=NULL, "
                    "  sources=NULL, unconfirmed_items=NULL, investigation=NULL "
                    "WHERE id=%s AND status IN ('completed','failed','cancelled') "
                    "  AND expires_at < now() "
                    "RETURNING id, key_id, world, query, scope_paths, scope_all, depth, status, "
                    "  error_code, answer, sources, unconfirmed_items, investigation, "
                    "  elapsed_ms, created_at, started_at, finished_at, expires_at, completion, stop_kind",
                    (job_id,),
                ).fetchone()
            return fresh if fresh is not None else row
    return row
