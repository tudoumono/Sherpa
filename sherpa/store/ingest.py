"""取り込み run（`ingest_runs`）の記録・参照。
設計: docs/design/data.md「KB（取り込み・範囲・同一性）」
"""
from __future__ import annotations

import math
import time

from psycopg.types.json import Json

from .db import _KB_ID, _connect, _ensure
from .es_marks import drop_world_in as _drop_es_marks_in
from .failed_docs import replace_failed_docs_in
from .ingest_history import (  # noqa: F401
    _VISIBLE_RUN,
    get_last_finished_run_brief,
    get_latest_completed_run_at,
    get_latest_es_run_summary,
    get_latest_es_success,
    get_latest_published_run_summary,
    get_latest_run_progress,
    get_latest_run_status,
    get_latest_terminal_run_failure,
    get_recent_es_attempts,
    get_run_mark,
    list_worlds_with_interrupted_latest_run,
)
from .ingest_queue import (  # noqa: F401
    ACTIVE_STATUSES,
    close_dead_extracting,
    count_queued_runs,
    enqueue_ingest_run,
    list_claimants_of_extracting_runs,
    restamp_queued_runs,
)
from .replace_rows import RUN_NS, ClaimedRun, RowLockLost, claim_row, drop_in, drop_world_rows, open_claim_connection


def add_ingest_run(world, layer="version", status="auto_published", source_doc_ids=None,
                   extraction_snapshot=None, published_snapshot=None, created_by="admin", op=None) -> dict:
    """完了した取り込み run を1行記録する。実際に Neo4j へ反映したときだけ `published_at` を入れる。
    列名 `version`・layer 値 `'version'` は DB 上の既存名で、引数は world 用語。
    """
    _ensure()
    published = published_snapshot is not None  # 反映実体があるときだけ入れる（reflect=False/failed は NULL）。
    with _connect() as c:
        return c.execute(
            "INSERT INTO ingest_runs (kb_id, version, layer, "
            "  source_doc_ids, status, extraction_snapshot, published_snapshot, created_by, op, published_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s, CASE WHEN %s THEN now() ELSE NULL END) "
            "RETURNING id, version, layer, status, source_doc_ids, extraction_snapshot, created_at, published_at",
            (_KB_ID, world, layer,
             Json(source_doc_ids or []), status, Json(extraction_snapshot or {}),
             Json(published_snapshot) if published_snapshot is not None else None,
             created_by, op, published)).fetchone()


def start_ingest_run(world, layer="version", created_by="admin", progress=None) -> dict:
    """取り込み run を開始時点で1行 INSERT する（`status='extracting'`）。完了時は `finish_ingest_run`（同じ行の UPDATE）で締める。行の存在が「実行が始まった」事実になり、起動時の孤児 `extracting` 検知の前提になる。
    `progress` は INSERT と同時に確定する初期進捗（省略時 NULL）。戻り値は `id` を含み、呼び出し元が run_id として使う。
    """
    _ensure()
    with _connect() as c:
        return c.execute(
            "INSERT INTO ingest_runs (kb_id, version, layer, status, progress, created_by) "
            "VALUES (%s,%s,%s,'extracting',%s,%s) "
            "RETURNING id, version, layer, status, progress, created_at",
            (_KB_ID, world, layer,
             Json(progress) if progress is not None else None,
             created_by)).fetchone()


def fail_close_if_extracting(run_id, *, reason: str, interrupted: bool = False, drop=None) -> bool:
    """`status='extracting'` のままの行だけを `failed` へ CAS で落とす。
    背景実行の最外周（`sherpa.ingest.background`）のセーフティネット専用: 各操作は自分の run を自分で terminal 化する契約で、果たされなかったときだけここが拾う。条件付き UPDATE にして、理由付きで確定済みの行を上書きしない。
    `drop`（`replace_guard.refused_check` の戻り値）があれば、閉じたときだけ同じトランザクションで入れ替えの行も消す。戻り値は実際に更新したか。
    """
    _ensure()
    with _connect() as c:
        row = c.execute(
            "UPDATE ingest_runs SET status='failed', "
            "  extraction_snapshot=jsonb_set("
            "    COALESCE(extraction_snapshot, '{}'::jsonb), '{flags}', "
            "    COALESCE(extraction_snapshot->'flags', '[]'::jsonb) || "
            "      jsonb_build_array(jsonb_build_object('doc', NULL, 'action', 'blocked', 'reason', %s::text)), "
            "    true) "
            "  || CASE WHEN %s THEN '{\"interrupted\": true}'::jsonb ELSE '{}'::jsonb END "
            "WHERE kb_id=%s AND id=%s AND status='extracting' "
            "RETURNING id", (reason, interrupted, _KB_ID, run_id)).fetchone()
        if row is not None and drop is not None:
            c.execute("DELETE FROM ingest_replacements WHERE id=%s AND lock_ns=%s AND lock_id=%s",
                      (drop.id, drop.lock_ns, drop.lock_id))
        return row is not None


def finish_ingest_run_and_confirm_world(run_id, world, *, status, extraction_snapshot=None,
                                        published_snapshot=None, source_doc_ids=None,
                                        sig=None, manifest=None, doc_count=None,
                                        scan_report=None, resolve_sig=None, failed_docs=None,
                                        publication=None, drop) -> dict:
    """run の完了確定と world 側の署名/manifest/doc_count/scan_report 確定を同一トランザクションで行う。
    `resolve_sig`＝このグラフが使った解決範囲の設定のハッシュ（`worlds.resolve_applied_sig` へ書く・None なら更新しない）。
    `failed_docs`（`{rel: 理由}`）を渡すと、失敗の一覧（`world_failed_docs`）も同じトランザクションで置き換える。
    `publication`（`publication.state.first_update` の戻り値）を渡すと、初回の公開記録も同じトランザクションで確定する（保存できなければ成功も取り消す）。
    `drop`＝入れ替えの行を同じトランザクションで消す印（`replace_guard.final_check` の戻り値か、消さないなら None）。既定値は持たない。
    回が `extracting` でなければ（lock を失い他で閉じられた回）何も確定せず `RowLockLost`。
    `sig` が None なら world 側の UPDATE は行わない。scan_report 等の計算は呼び出し前に済ませておくこと（トランザクション内は軽量な UPDATE 2本のみ）。
    """
    _ensure()
    published = published_snapshot is not None
    with _connect() as c:
        rec = c.execute(
            "UPDATE ingest_runs SET status=%s, extraction_snapshot=%s, published_snapshot=%s, "
            "  source_doc_ids=%s, progress=NULL, "
            "  published_at=CASE WHEN %s THEN now() ELSE published_at END "
            "WHERE kb_id=%s AND id=%s AND status='extracting' "
            "RETURNING id, version, layer, status, source_doc_ids, extraction_snapshot, created_at, published_at",
            (status, Json(extraction_snapshot or {}),
             Json(published_snapshot) if published_snapshot is not None else None,
             Json(source_doc_ids or []), published, _KB_ID, run_id)).fetchone()
        if rec is None:
            raise RowLockLost(f"回が実行中ではありません（他の処理が閉じました）: run={run_id}")
        if sig is not None:
            sets = ["last_sig=%s", "last_synced_at=now()"]
            params: list = [sig]
            if manifest is not None:
                sets.append("last_manifest=%s")
                params.append(Json(manifest))
            if doc_count is not None:
                sets.append("last_doc_count=%s")
                params.append(doc_count)
            if scan_report is not None:
                sets.append("last_scan_report=%s")
                sets.append("last_scan_report_at=now()")
                params.append(Json(scan_report))
            if resolve_sig is not None:
                sets.append("resolve_applied_sig=%s")
                params.append(resolve_sig)
            params += [_KB_ID, world]
            c.execute(f"UPDATE worlds SET {', '.join(sets)} WHERE kb_id=%s AND world_id=%s", params)
        if failed_docs is not None:
            replace_failed_docs_in(c, world, failed_docs)
        if publication is not None:
            from ..publication import state
            state.save_update(c, *publication)
        if drop is not None:
            drop_in(c, drop)
        return rec


def finish_ingest_run_and_delete_world(run_id, world, *, status, extraction_snapshot=None) -> tuple:
    """run の完了確定と world レジストリ行の削除を同一トランザクションで行う（`worlds.delete` 専用）。
    回が `extracting` でなければ world 行を消さず `RowLockLost`。派生物の wipe が成功した後だけ呼ぶ（失敗時は呼ばず world 行を残す）。その資料フォルダの入れ替えの行は 1 文書の行も含めて全部消し、ES の部分更新の控えも消す。戻り値は `(run の更新後の行, world 行が実際に削除されたか)`。
    """
    _ensure()
    with _connect() as c:
        rec = c.execute(
            "UPDATE ingest_runs SET status=%s, extraction_snapshot=%s, progress=NULL "
            "WHERE kb_id=%s AND id=%s AND status='extracting' "
            "RETURNING id, version, layer, status, source_doc_ids, extraction_snapshot, created_at, published_at",
            (status, Json(extraction_snapshot or {}), _KB_ID, run_id)).fetchone()
        if rec is None:
            raise RowLockLost(f"回が実行中ではありません（他の処理が閉じました）: run={run_id}")
        n = c.execute("DELETE FROM worlds WHERE kb_id=%s AND world_id=%s", (_KB_ID, world)).rowcount
        drop_world_rows(c, world)
        _drop_es_marks_in(c, world)
        return rec, n > 0


def finish_ingest_run_and_drop_row(run_id, *, drop, status, extraction_snapshot=None, published_snapshot=None,
                                   source_doc_ids=None) -> dict:
    """`finish_ingest_run` と同じ更新に、入れ替えの行を消す（`drop` は `replace_guard.final_check` の戻り値）を同じトランザクションで足す。
    回が `extracting` でない、または行の lock の鍵が自分のものでなければ `RowLockLost` で、記録ごと取り消す。
    """
    _ensure()
    published = published_snapshot is not None
    with _connect() as c:
        rec = c.execute(
            "UPDATE ingest_runs SET status=%s, extraction_snapshot=%s, published_snapshot=%s, "
            "  source_doc_ids=%s, progress=NULL, "
            "  published_at=CASE WHEN %s THEN now() ELSE published_at END "
            "WHERE kb_id=%s AND id=%s AND status='extracting' "
            "RETURNING id, version, layer, status, source_doc_ids, extraction_snapshot, created_at, published_at",
            (status, Json(extraction_snapshot or {}),
             Json(published_snapshot) if published_snapshot is not None else None,
             Json(source_doc_ids or []), published, _KB_ID, run_id)).fetchone()
        if rec is None:
            raise RowLockLost(f"回が実行中ではありません（他の処理が閉じました）: run={run_id}")
        drop_in(c, drop)
        return rec


def update_ingest_run_progress(run_id, progress: dict) -> None:
    """実行中 run の逐次進捗を上書きする（`status='extracting'` の間だけ意味を持つ・best-effort で、失敗しても取り込み自体は失敗にしない）。"""
    _ensure()
    with _connect() as c:
        c.execute("UPDATE ingest_runs SET progress=%s WHERE kb_id=%s AND id=%s",
                  (Json(progress), _KB_ID, run_id))


def update_ingest_run_snapshot(run_id, extraction_snapshot: dict) -> None:
    """実行中 run の `extraction_snapshot` に段の途中までの観測をマージする。"""
    _ensure()
    with _connect() as c:
        c.execute(
            "UPDATE ingest_runs SET extraction_snapshot="
            "  COALESCE(extraction_snapshot, '{}'::jsonb) || (%s)::jsonb "
            "WHERE kb_id=%s AND id=%s AND status='extracting'",
            (Json(extraction_snapshot), _KB_ID, run_id))


def finish_ingest_run(run_id, *, status, extraction_snapshot=None, published_snapshot=None,
                      source_doc_ids=None) -> dict:
    """`start_ingest_run` が確保した行を完了状態へ更新する（UPDATE）。
    `published_snapshot` が None でないときだけ `published_at` を確定する。`progress` は完了時に NULL へ戻す。
    `extracting` の回だけ更新し、閉じられた回には何もせず None を返す。
    """
    _ensure()
    published = published_snapshot is not None
    with _connect() as c:
        return c.execute(
            "UPDATE ingest_runs SET status=%s, extraction_snapshot=%s, published_snapshot=%s, "
            "  source_doc_ids=%s, progress=NULL, "
            "  published_at=CASE WHEN %s THEN now() ELSE published_at END "
            "WHERE kb_id=%s AND id=%s AND status='extracting' "
            "RETURNING id, version, layer, status, source_doc_ids, extraction_snapshot, created_at, published_at",
            (status, Json(extraction_snapshot or {}),
             Json(published_snapshot) if published_snapshot is not None else None,
             Json(source_doc_ids or []), published, _KB_ID, run_id)).fetchone()


def downgrade_orphaned_extracting_runs(world=None, *, legacy_only=False, claimed_by=None) -> list:
    """居ないプロセスの孤児 `extracting` run を `failed`（中断）へ格下げし、格下げした run の id 一覧を返す。
    `world=None` は全 world 一括。`world` 指定はその world だけ。
    `legacy_only=True` はワーカーに拾われていない行（`claimed_by IS NULL`＝0.18.x の Web アプリがプロセス内で動かしていたもの）だけ、
    `claimed_by` 指定はそのワーカーが拾った行だけを対象にする。どちらも無ければ全ての `extracting`。
    強制終了直前までの `progress` と `extraction_snapshot` は診断用に保持する。
    """
    _ensure()
    q = ("UPDATE ingest_runs SET status='failed', "
        "  extraction_snapshot=COALESCE(extraction_snapshot, '{}'::jsonb) "
        "    || '{\"interrupted\": true}'::jsonb "
        "WHERE kb_id=%s AND status='extracting'")
    params = [_KB_ID]
    if world is not None:
        q += " AND version=%s"
        params.append(world)
    if legacy_only:
        q += " AND claimed_by IS NULL"
    if claimed_by is not None:
        q += " AND claimed_by=%s"
        params.append(claimed_by)
    q += " RETURNING id"
    with _connect() as c:
        return [r["id"] for r in c.execute(q, params).fetchall()]


def list_ingest_runs(world=None, limit=50, *, connect_timeout: float | None = None,
                     statement_timeout_ms: int | None = None) -> list:
    """取り込み run 一覧（新しい順）。world 指定で絞る。行キー `version` は DB 上の既存名。
    `connect_timeout`/`statement_timeout_ms`（省略可・None＝無期限）は接続確立後に `SET LOCAL statement_timeout` を残り時間で発行する。`_ensure()` の消費分も差し引き、残りが 0 以下なら接続せず `TimeoutError` を送出する。
    """
    budget_started = time.monotonic()
    _ensure(connect_timeout=connect_timeout)
    connect_kwargs = {}
    if connect_timeout is not None:
        remaining = connect_timeout - (time.monotonic() - budget_started)
        if remaining <= 0:
            raise TimeoutError(f"list_ingest_runs({world!r}): budget exhausted before connecting")
        connect_kwargs["connect_timeout"] = max(1, math.ceil(remaining))
    q = ("SELECT id, version, layer, status, source_doc_ids, extraction_snapshot, "
         "created_at, published_at FROM ingest_runs WHERE kb_id=%s")
    params = [_KB_ID]
    if world is not None:
        q += " AND version=%s"
        params.append(world)
    q += " ORDER BY id DESC LIMIT %s"
    params.append(limit)
    with _connect(**connect_kwargs) as c:
        if statement_timeout_ms is not None:
            elapsed_ms = (time.monotonic() - budget_started) * 1000
            remaining_ms = max(1, int(statement_timeout_ms - elapsed_ms))
            # SET LOCAL にして、返却後の接続へ statement_timeout を残さない。
            c.execute(f"SET LOCAL statement_timeout = '{remaining_ms}ms'")
        return c.execute(q, params).fetchall()


def get_latest_run_summary(world, *, connect_timeout: float | None = None,
                           statement_timeout_ms: int | None = None) -> dict | None:
    """最新 run（成否問わず）1件の軽量列（`id`/`status`/`extraction_snapshot`/`progress`/`created_at`）だけを引く（`source_doc_ids` を読まない）。
    `progress` は通常 `status='extracting'` の間だけ値を持つが、強制終了で格下げした run は最後の値を保持する。
    `connect_timeout`/`statement_timeout_ms` は `list_ingest_runs` と同じ方式。
    """
    budget_started = time.monotonic()
    _ensure(connect_timeout=connect_timeout)
    connect_kwargs = {}
    if connect_timeout is not None:
        remaining = connect_timeout - (time.monotonic() - budget_started)
        if remaining <= 0:
            raise TimeoutError(f"get_latest_run_summary({world!r}): budget exhausted before connecting")
        connect_kwargs["connect_timeout"] = max(1, math.ceil(remaining))
    with _connect(**connect_kwargs) as c:
        if statement_timeout_ms is not None:
            elapsed_ms = (time.monotonic() - budget_started) * 1000
            remaining_ms = max(1, int(statement_timeout_ms - elapsed_ms))
            # SET LOCAL にして、返却後の接続へ statement_timeout を残さない。
            c.execute(f"SET LOCAL statement_timeout = '{remaining_ms}ms'")
        return c.execute(
            "SELECT id, status, extraction_snapshot, progress, created_at FROM ingest_runs "
            f"WHERE kb_id=%s AND version=%s AND {_VISIBLE_RUN} ORDER BY id DESC LIMIT 1",
            (_KB_ID, world)).fetchone()


def claim_queued_run(worker_id, app_version) -> ClaimedRun | None:
    """自分と同じ版の依頼を古い順に 1 件 `extracting` へ進め、その回の lock と入れ替えの行を付けて返す（無ければ None）。
    ① 専用の接続（プール禁止）で `FOR UPDATE SKIP LOCKED` ② 回の lock（`RUN_NS`, id）③ `extracting` へ更新 ④ 行を作る（あれば受け継ぐ）を 1 トランザクションで行う。
    操作名は `extraction_snapshot.op` にも残す（中断した run を起動時に再開してよいかの判定が読む）。接続を閉じるまで lock を持つ。
    更新待機中は拾わず、依頼を順番待ちのまま残す。
    """
    from sherpa.update_wait import accepting
    conn = open_claim_connection()
    run = None
    try:
        with conn.transaction():
            picked = None if not accepting(conn) else conn.execute(
                "SELECT id FROM ingest_runs WHERE kb_id=%s AND status='queued' "
                "AND app_version IS NOT DISTINCT FROM %s ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1",
                (_KB_ID, app_version)).fetchone()
            if picked is not None:
                conn.execute("SELECT pg_advisory_lock(%s, %s)", (RUN_NS, picked["id"]))
                run = conn.execute(
                    "UPDATE ingest_runs SET status='extracting', claimed_by=%s, "
                    "  extraction_snapshot=COALESCE(extraction_snapshot, '{}'::jsonb) || jsonb_build_object('op', op) "
                    "WHERE id=%s RETURNING id, version, op, payload, created_by",
                    (worker_id, picked["id"])).fetchone()
                from ..publication.storage import select_claim_registry
                select_claim_registry(conn, run["version"])
                claim_row(conn, run["version"], run["id"], run["op"],
                          doc=(run["payload"] or {}).get("rel", "") if run["op"] == "reconvert" else "")
    except BaseException:
        conn.close()
        raise
    if run is None:
        conn.close()
        return None
    return ClaimedRun(run, conn)
