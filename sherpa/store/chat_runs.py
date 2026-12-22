"""チャットターンの受付と実行記録（`chat_turn_runs`）・外部ジョブの実行枠（`codex_job_slots`）の永続化。読み書きの唯一の窓口。
1 ターン 1 行。状態は `queued`/`running`/`completed`/`stopped`/`failed`/`interrupted` の 6 値。`queued` と `running` が「終わっていない」（`UNFINISHED_SQL`）。
受付は `queued` の予約（`request` が空）を足し、会話が決まったら会話・依頼の中身（`request`）・版（`app_version`）を 1 文で書いて公開する。
回答のワーカー（`answer_worker`）が同じ版の公開済みの行を取り出して `running`・持ち主（`claimed_by`）にし、終わりの状態を書くときに `request` を空にする。
`conversation_ref` はそのターンが始まった会話の番号（外部キーなし・結び付けの後は変えない）で、空なら会話が決まる前の予約（枠に数え、一覧・取得・購読・停止には出さない）。
`conversation_id`（外部キー）は会話が今もあるか。会話を消されたターンも、元の番号で一覧・取得・購読・停止に出る。
`progress` は実行中の調査の記録（node イベント）の途中経過で、プロセスが消えたあとの回収（`chat_run_journal.recover_unfinished`）が会話に残す材料になる。
出来事の列（`chat_turn_events`）の件数・バイト・番号はこの行が持ち、出来事の読み書きは `store/chat_events.py`。
終わっていない行がある会話は消せない（`store.delete_conversation` が断る）。会話を消すと、終わった行は一緒に消える。
表の作成はこのモジュールが持つ（`_SCHEMA` には含めず、最初の利用時に 1 回だけ冪等に作る。古い形の表は中身を引き継がずに作り直す）。
設計: docs/design/chat.md「停止と同時実行」
"""
from __future__ import annotations

import threading
from datetime import datetime

from psycopg.types.json import Json

from .db import _connect, _dsn, _ensure

STATUSES = ("queued", "running", "completed", "stopped", "failed", "interrupted")
# 「終わっていない」（受付の予約・公開済みで取り出し待ち・実行中）。
UNFINISHED = ("queued", "running")
UNFINISHED_SQL = "status IN ('queued','running')"

# 受付（同じ会話・利用者・全体の数え）と外部ジョブの取り出しを直列化する advisory lock の鍵（トランザクションの間だけ持つ）。
_ADMIT_LOCK_KEY = 0x5348_4348_4154_0001

_DDL = (
    """DO $$ BEGIN
      IF to_regclass('chat_turn_runs') IS NOT NULL AND (NOT EXISTS (
          SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('chat_turn_runs')
            AND attname = 'conversation_ref' AND NOT attisdropped) OR NOT EXISTS (
          SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('chat_turn_runs')
            AND attname = 'request' AND NOT attisdropped) OR EXISTS (
          SELECT 1 FROM pg_constraint WHERE conrelid = to_regclass('chat_turn_runs') AND contype = 'f'
            AND confrelid = to_regclass('conversations') AND confdeltype <> 'n')) THEN
        DROP TABLE chat_turn_runs CASCADE;
        DROP TABLE IF EXISTS chat_turn_events;
      END IF;
    END $$""",
    """CREATE TABLE IF NOT EXISTS chat_turn_runs (
        turn_id TEXT PRIMARY KEY,
        conversation_id INTEGER REFERENCES conversations(id) ON DELETE SET NULL,
        conversation_ref INTEGER,
        user_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued',
        started_at TIMESTAMPTZ NOT NULL,
        finished_at TIMESTAMPTZ,
        scope_paths JSONB,
        stop_requested_at TIMESTAMPTZ,
        stop_seen_at TIMESTAMPTZ,
        progress JSONB,
        events_dropped INTEGER NOT NULL DEFAULT 0,
        save_failures INTEGER NOT NULL DEFAULT 0,
        end_reason TEXT,
        event_seq INTEGER NOT NULL DEFAULT 0,
        event_count INTEGER NOT NULL DEFAULT 0,
        event_bytes BIGINT NOT NULL DEFAULT 0,
        events_trimmed INTEGER NOT NULL DEFAULT 0,
        events_cleared_at TIMESTAMPTZ,
        request JSONB,
        app_version TEXT,
        claimed_by TEXT,
        claimed_at TIMESTAMPTZ
    )""",
    f"CREATE INDEX IF NOT EXISTS chat_turn_runs_unfinished ON chat_turn_runs(started_at) WHERE {UNFINISHED_SQL}",
    "CREATE INDEX IF NOT EXISTS chat_turn_runs_claimable ON chat_turn_runs(started_at, turn_id) "
    "WHERE status='queued' AND request IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS chat_turn_runs_conversation ON chat_turn_runs(conversation_id)",
    "CREATE INDEX IF NOT EXISTS chat_turn_runs_events_held ON chat_turn_runs(finished_at) "
    f"WHERE NOT {UNFINISHED_SQL} AND events_cleared_at IS NULL",
    """CREATE TABLE IF NOT EXISTS chat_turn_events (
        turn_id TEXT NOT NULL REFERENCES chat_turn_runs(turn_id) ON DELETE CASCADE,
        seq INTEGER NOT NULL,
        body TEXT NOT NULL,
        nbytes INTEGER NOT NULL,
        PRIMARY KEY (turn_id, seq)
    )""",
    """CREATE TABLE IF NOT EXISTS codex_job_slots (
        job_id TEXT PRIMARY KEY,
        reserved_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
)

_TURN_COLS = ("turn_id, conversation_ref AS conversation_id, user_id, status, started_at, scope_paths, "
              "(events_cleared_at IS NOT NULL) AS events_cleared, finished_at")

_ready_dsn: str | None = None
_ready_lock = threading.Lock()


def _ensure_table() -> None:
    """接続先ごとに 1 回だけ表を作る（`_SCHEMA` の初期化が済んでから）。"""
    global _ready_dsn
    dsn = _dsn()
    if _ready_dsn == dsn:
        return
    with _ready_lock:
        if _ready_dsn == dsn:
            return
        _ensure()
        with _connect() as c:
            c.execute("SELECT pg_advisory_xact_lock(%s)", (_ADMIT_LOCK_KEY,))
            for stmt in _DDL:
                c.execute(stmt)
        _ready_dsn = dsn


# ---- 受付（枠の予約）-------------------------------------------------------------------------------

def _lock_admission(c) -> None:
    """受付の数えと行の追加を直列化する（呼んだトランザクションの終わりまで持つ）。"""
    c.execute("SELECT pg_advisory_xact_lock(%s)", (_ADMIT_LOCK_KEY,))


def _count_unfinished(c) -> int:
    """全体の数＝終わっていないチャットのターン（予約を含む）＋外部ジョブの実行枠。"""
    return c.execute(
        f"SELECT (SELECT count(*) FROM chat_turn_runs WHERE {UNFINISHED_SQL}) "
        "     + (SELECT count(*) FROM codex_job_slots) AS n").fetchone()["n"]


def count_unfinished() -> int:
    _ensure_table()
    with _connect() as c:
        return _count_unfinished(c)


def reserve_turn(*, turn_id: str, user_id: str, started_at: datetime, conversation_id: int | None,
                 scope_paths: list[str] | None, max_per_user: int, max_global: int,
                 scope_all: bool = False) -> str | None:
    """枠を数えてから `queued` の予約の行（`request` は空）を足す。断ったときはその種類（`missing`/`conversation`/`global`/`user`）を返し、行は足さない。
    ① 受付の lock ② 会話が在るか・同じ会話の終わっていないターン（`conversation_id` を渡したときだけ）③ 全体 ④ 利用者、の順に数える。
    """
    from sherpa.update_wait import check_admission
    _ensure_table()
    with _connect() as c:
        _lock_admission(c)
        check_admission(c)
        if conversation_id is not None and not c.execute(
                "SELECT 1 FROM conversations WHERE id=%s AND deleted_at IS NULL", (conversation_id,)).fetchone():
            return "missing"
        if conversation_id is not None and c.execute(
                f"SELECT 1 FROM chat_turn_runs WHERE {UNFINISHED_SQL} AND conversation_id=%s LIMIT 1",
                (conversation_id,)).fetchone():
            return "conversation"
        if _count_unfinished(c) >= max_global:
            return "global"
        if c.execute(f"SELECT count(*) AS n FROM chat_turn_runs WHERE {UNFINISHED_SQL} AND user_id=%s",
                     (user_id,)).fetchone()["n"] >= max_per_user:
            return "user"
        c.execute(
            "INSERT INTO chat_turn_runs (turn_id, conversation_id, conversation_ref, user_id, status, started_at, "
            "  scope_paths) VALUES (%s,%s,%s,%s,'queued',%s,%s)",
            (turn_id, conversation_id, conversation_id, user_id, started_at,
             Json({"scope_paths": list(scope_paths), "scope_all": bool(scope_all)}) if scope_paths is not None else None))
    return None


class ReservationGone(RuntimeError):
    """公開しようとした予約の行が無い（回収が古い予約として消した等）。"""


def publish_turn(turn_id: str, conversation_id: int, request: dict, app_version: str | None) -> None:
    """予約の行に会話・依頼の中身・版を 1 文で書く（公開。`conversation_ref` はこの後は変えない）。これで取り出せるようになる。
    予約の行が無ければ `ReservationGone`。
    """
    _ensure_table()
    with _connect() as c:
        n = c.execute("UPDATE chat_turn_runs SET conversation_id=%s, conversation_ref=%s, request=%s, app_version=%s "
                      "WHERE turn_id=%s AND status='queued' AND request IS NULL",
                      (conversation_id, conversation_id, Json(request), app_version, turn_id)).rowcount
    if n != 1:
        raise ReservationGone(f"公開する予約の行がありません: turn_id={turn_id}")


_CLAIMED_COLS = "turn_id, conversation_ref, user_id, started_at, request, stop_requested_at, claimed_at"


def claim_turns(worker_id: str, app_version: str | None) -> list[dict]:
    """公開済みの `queued` の行のうち、同じ版のものを全部取り出して `running`・持ち主 `worker_id` にする（古い順に返す）。
    守ること: ほかの取り出しと同じ行を取り合わない（`FOR UPDATE SKIP LOCKED`）。
    """
    _ensure_table()
    with _connect() as c:
        rows = c.execute(
            "UPDATE chat_turn_runs SET status='running', claimed_by=%s, claimed_at=now() WHERE turn_id IN ("
            "  SELECT turn_id FROM chat_turn_runs WHERE status='queued' AND request IS NOT NULL "
            "  AND app_version IS NOT DISTINCT FROM %s ORDER BY started_at, turn_id FOR UPDATE SKIP LOCKED) "
            f"RETURNING {_CLAIMED_COLS}",
            (worker_id, app_version)).fetchall()
    return sorted(rows, key=lambda r: (r["started_at"], r["turn_id"]))


def list_claimed(worker_id: str, after: datetime | None) -> list[dict]:
    """`worker_id` が持つ `running` の行のうち、取り出した時刻（`claimed_at`）が `after` より後のもの（`after` が None なら全部・古い順）。
    `claim_turns` と同じ欄を返す（取り出しの応答を失った回の行を探す）。
    """
    _ensure_table()
    with _connect() as c:
        return c.execute(
            f"SELECT {_CLAIMED_COLS} FROM chat_turn_runs WHERE status='running' AND claimed_by=%s "
            "AND (%s::timestamptz IS NULL OR claimed_at > %s) ORDER BY started_at, turn_id",
            (worker_id, after, after)).fetchall()


def cancel_reservation(turn_id: str) -> None:
    """予約を取り消す（行ごと消す）。"""
    _ensure_table()
    with _connect() as c:
        c.execute("DELETE FROM chat_turn_runs WHERE turn_id=%s", (turn_id,))


# ---- 購読・停止・実行中の一覧 ---------------------------------------------------------------------------

def get_turn(turn_id: str) -> dict | None:
    """ターン 1 件（購読・停止の権限の確かめに使う欄）。無ければ None。"""
    _ensure_table()
    with _connect() as c:
        return c.execute(f"SELECT {_TURN_COLS} FROM chat_turn_runs WHERE turn_id=%s "
                         "AND NOT EXISTS (SELECT 1 FROM conversations c WHERE c.id=conversation_ref "
                         "AND c.origin='publication' AND NOT EXISTS (SELECT 1 FROM users u "
                         "WHERE u.uid=c.user_id AND u.role='admin' AND u.status='active'))",
                         (turn_id,)).fetchone()


def list_unfinished(user_id: str | None) -> list[dict]:
    """会話に結び付いた終わっていない行（古い順・会話を消されたものを含む）。`user_id` が None なら全員分。"""
    _ensure_table()
    with _connect() as c:
        return c.execute(
            f"SELECT {_TURN_COLS} FROM chat_turn_runs "
            f"WHERE {UNFINISHED_SQL} AND conversation_ref IS NOT NULL AND (%s::text IS NULL OR user_id=%s) "
            "AND NOT EXISTS (SELECT 1 FROM conversations c WHERE c.id=conversation_ref AND c.origin='publication') "
            "ORDER BY started_at, turn_id", (user_id, user_id)).fetchall()


def request_stop(turn_id: str, user_id: str, *, any_user: bool) -> bool:
    """終わっていない行に止める依頼の時刻を書く（本人のターンだけ・`any_user` は本人一致を外す）。書けたら True。"""
    _ensure_table()
    with _connect() as c:
        return c.execute(
            "UPDATE chat_turn_runs SET stop_requested_at=COALESCE(stop_requested_at, now()) "
            f"WHERE turn_id=%s AND {UNFINISHED_SQL} AND conversation_ref IS NOT NULL AND (user_id=%s OR %s) "
            "RETURNING turn_id",
            (turn_id, user_id, any_user)).fetchone() is not None


def mark_stop_seen(turn_ids: list[str]) -> None:
    """実行の側が止める合図を立てたことを書く（`stop_settled` が待つ印）。"""
    if not turn_ids:
        return
    _ensure_table()
    with _connect() as c:
        c.execute("UPDATE chat_turn_runs SET stop_seen_at=COALESCE(stop_seen_at, now()) WHERE turn_id = ANY(%s)",
                  (list(turn_ids),))


def stop_settled(turn_id: str) -> bool:
    """止める依頼が実行の側に届いたか、ターンが終わっている（行が無いときも True）。"""
    _ensure_table()
    with _connect() as c:
        row = c.execute("SELECT status, stop_seen_at FROM chat_turn_runs WHERE turn_id=%s", (turn_id,)).fetchone()
    return row is None or row["status"] not in UNFINISHED or row["stop_seen_at"] is not None


def stop_requested(turn_ids: list[str]) -> list[str]:
    """渡したターンのうち、止める依頼が付いた `running` のもの。"""
    if not turn_ids:
        return []
    _ensure_table()
    with _connect() as c:
        return [r["turn_id"] for r in c.execute(
            "SELECT turn_id FROM chat_turn_runs WHERE turn_id = ANY(%s) AND status='running' "
            "AND stop_requested_at IS NOT NULL", (list(turn_ids),)).fetchall()]


# ---- 実行の記録 -----------------------------------------------------------------------------------

def save_progress(*, turn_id: str, nodes: list[dict], events_dropped: int, save_failures: int,
                  partial_text: str = "") -> None:
    """途中経過（調査の記録と、あれば回答の途中の本文）を保存する。終了済みの行は書き換えない。"""
    _ensure_table()
    with _connect() as c:
        c.execute(
            "UPDATE chat_turn_runs SET progress=%s, events_dropped=%s, save_failures=%s "
            "WHERE turn_id=%s AND status='running'",
            (Json({"nodes": nodes, **({"partial_text": partial_text} if partial_text else {})}),
             events_dropped, save_failures, turn_id))


def finish_run(*, turn_id: str, status: str, reason: str | None, keep_progress: bool, events_dropped: int,
               save_failures: int, progress: dict | None = None) -> bool:
    """実行中の行を終わりの状態にする。`running` のままの行だけを更新し、既に終わった行（停止処理が先に中断にした等）は触らない。
    更新したら True。`keep_progress=False`（完了）は途中経過を消す（回答と記録は `messages` に保存済み）。
    `progress` を渡すと、終わりの状態と同じ書き込みで途中経過をその値にする（失敗・停止の直前の記録を状態と一緒に残す）。
    """
    if status not in STATUSES or status in UNFINISHED:
        raise ValueError(f"invalid final status: {status!r}")
    _ensure_table()
    with _connect() as c:
        n = c.execute(
            "UPDATE chat_turn_runs SET status=%s, finished_at=now(), end_reason=%s, request=NULL, "
            "  events_dropped=%s, save_failures=%s, "
            "  progress=CASE WHEN NOT %s THEN NULL WHEN %s::jsonb IS NOT NULL THEN %s::jsonb ELSE progress END "
            "WHERE turn_id=%s AND status='running'",
            (status, reason, events_dropped, save_failures, keep_progress,
             Json(progress) if progress is not None else None, Json(progress) if progress is not None else None,
             turn_id)).rowcount
    return n > 0


def drop_reservation(turn_id: str) -> bool:
    """会話に結び付く前の予約（終わっていない行）を消す。消したら True。"""
    _ensure_table()
    with _connect() as c:
        return c.execute(f"DELETE FROM chat_turn_runs WHERE turn_id=%s AND {UNFINISHED_SQL} "
                         "AND conversation_ref IS NULL RETURNING turn_id", (turn_id,)).fetchone() is not None


class TurnNotOwned(RuntimeError):
    """実行の側が保存しようとしたターンが、もう自分の実行中でない（ほかのプロセスの回収が中断にした等）。"""


_BOUND = threading.local()


def bind_turn(turn_id: str | None, owner: str | None = None) -> None:
    """このスレッドを実行中のターンに結び付ける（`None` で外す）。結び付いている間、`store.add_message` は `lock_own_turn` を通る。"""
    _BOUND.turn = (turn_id, owner) if turn_id is not None else None


def lock_own_turn(c) -> None:
    """このスレッドが結び付いたターンの行を、呼んだトランザクションの終わりまで共有ロックする。もう `running`・持ち主が `owner` でなければ `TurnNotOwned`。
    結び付いていなければ何もしない。
    """
    bound = getattr(_BOUND, "turn", None)
    if bound is None:
        return
    turn_id, owner = bound
    if c.execute("SELECT 1 FROM chat_turn_runs WHERE turn_id=%s AND status='running' "
                 "AND (%s::text IS NULL OR claimed_by=%s) FOR SHARE", (turn_id, owner, owner)).fetchone() is None:
        raise TurnNotOwned(f"もう実行中でないターンです: turn_id={turn_id}")


def has_unfinished_of_conversation(c, conversation_id: int) -> bool:
    """会話を消すトランザクションの中で、その会話に終わっていない行（予約・公開済み・実行中）があるか。"""
    return c.execute(f"SELECT 1 FROM chat_turn_runs WHERE conversation_id=%s AND {UNFINISHED_SQL} LIMIT 1",
                     (conversation_id,)).fetchone() is not None


def delete_finished_of_conversation(c, conversation_id: int) -> None:
    """会話を消すトランザクションの中で、その会話の終わった行を消す。"""
    c.execute(f"DELETE FROM chat_turn_runs WHERE conversation_id=%s AND NOT {UNFINISHED_SQL}", (conversation_id,))


# 回収の対象の条件（回収の中の読み出しと、回収が要るかの軽い問い合わせで同じ式を使う）。
# 公開済みで取り出されないまま `%(queued)s` 秒を過ぎた行・会話が決まる前の予約のまま `%(reserved)s` 秒を過ぎた行。
_STALE_QUEUED_SQL = ("status='queued' AND request IS NOT NULL "
                     "AND started_at < now() - make_interval(secs => %(queued)s)")
_STALE_RESERVATION_SQL = ("status='queued' AND request IS NULL "
                          "AND started_at < now() - make_interval(secs => %(reserved)s)")
# 持ち主を確かめる要のある実行中の行（持ち主が空か、持ち主の心拍が `%(beat)s` 秒より古い・止まりかけ）。
_SUSPECT_RUNNING_SQL = ("status='running' AND (claimed_by IS NULL OR NOT EXISTS ("
                        "SELECT 1 FROM ingest_workers w WHERE w.worker_id = chat_turn_runs.claimed_by "
                        "AND w.state <> 'stopping' AND w.beat_at > now() - make_interval(secs => %(beat)s)))")


def has_recovery_candidates(*, queued_seconds: float, reservation_seconds: float, beat_stale_seconds: float,
                            also: tuple[str, ...] = ()) -> bool:
    """回収の対象になりうる行があるか（プールの接続の問い合わせ 1 つ）。`also` はほかの表の対象の式（同じ名前の引数 `beat` を使える）。"""
    _ensure_table()
    extra = "".join(f" OR ({sql})" for sql in also)
    with _connect() as c:
        return c.execute(
            f"SELECT EXISTS (SELECT 1 FROM chat_turn_runs WHERE ({_SUSPECT_RUNNING_SQL}) "
            f"OR ({_STALE_QUEUED_SQL}) OR ({_STALE_RESERVATION_SQL})){extra} AS hit",
            {"queued": queued_seconds, "reserved": reservation_seconds, "beat": beat_stale_seconds}).fetchone()["hit"]


_RUN_COLS = ("turn_id, conversation_id, conversation_ref, user_id, status, started_at, finished_at, progress, "
             "events_dropped, save_failures, end_reason, claimed_by, app_version")


def list_running() -> list[dict]:
    """状態が `running`（実行中）の行（古い順）。"""
    _ensure_table()
    with _connect() as c:
        return c.execute(f"SELECT {_RUN_COLS} FROM chat_turn_runs WHERE status='running' "
                         "ORDER BY started_at, turn_id").fetchall()


def list_stale_queued(older_than_seconds: float) -> list[dict]:
    """公開済みの `queued` のまま `older_than_seconds` 秒を過ぎた行（古い順）。"""
    _ensure_table()
    with _connect() as c:
        return c.execute(
            f"SELECT {_RUN_COLS} FROM chat_turn_runs WHERE {_STALE_QUEUED_SQL} ORDER BY started_at, turn_id",
            {"queued": older_than_seconds}).fetchall()


def take_queued(turn_id: str, holder: str) -> dict | None:
    """公開済みの `queued` の行 1 件を、取り出しと同じ書き込みで `running`・持ち主 `holder` にする（回収が中断にする前に取る）。
    取れたら行（`request` を含む）を返す。ほかが先に取り出していたら None。
    """
    _ensure_table()
    with _connect() as c:
        return c.execute(
            "UPDATE chat_turn_runs SET status='running', claimed_by=%s, claimed_at=now() "
            "WHERE turn_id=%s AND status='queued' AND request IS NOT NULL "
            f"RETURNING {_RUN_COLS}, request", (holder, turn_id)).fetchone()


def drop_stale_reservations(older_than_seconds: float) -> list[str]:
    """会話が決まる前の予約（`request` が空の `queued`）のまま `older_than_seconds` 秒を過ぎた行を消す。消した turn_id を返す。"""
    _ensure_table()
    with _connect() as c:
        return [r["turn_id"] for r in c.execute(
            f"DELETE FROM chat_turn_runs WHERE {_STALE_RESERVATION_SQL} RETURNING turn_id",
            {"reserved": older_than_seconds}).fetchall()]


def get_run(turn_id: str) -> dict | None:
    _ensure_table()
    with _connect() as c:
        return c.execute(f"SELECT {_RUN_COLS} FROM chat_turn_runs WHERE turn_id=%s", (turn_id,)).fetchone()


def mark_interrupted(turn_id: str, reason: str, progress: dict | None = None) -> bool:
    """`running` の行を `interrupted` にする。更新したら True（他が先に終わらせていたら False）。
    `progress` を渡すと、同じ書き込みで途中経過をその値にする。
    """
    _ensure_table()
    with _connect() as c:
        n = c.execute(
            "UPDATE chat_turn_runs SET status='interrupted', finished_at=now(), end_reason=%s, request=NULL, "
            "  progress=COALESCE(%s::jsonb, progress) "
            "WHERE turn_id=%s AND status='running'",
            (reason, Json(progress) if progress is not None else None, turn_id)).rowcount
    return n > 0


def has_assistant_message_since(conversation_id: int, since: datetime) -> bool:
    """会話に、`since` 以降の assistant メッセージがあるか（回答は保存済みなのに終了の記録だけが残らなかったターンの見分け）。"""
    _ensure()
    with _connect() as c:
        return c.execute(
            "SELECT 1 FROM messages WHERE conversation_id=%s AND role='assistant' AND created_at >= %s LIMIT 1",
            (conversation_id, since)).fetchone() is not None
