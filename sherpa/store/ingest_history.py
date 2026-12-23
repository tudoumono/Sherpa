"""取り込み履歴から画面表示・再開判定に使う情報を取得する。"""
from __future__ import annotations

from .db import _KB_ID, _connect, _connect_bounded, _ensure, _ensure_unless_bounded


def list_worlds_with_interrupted_latest_run() -> list:
    """最新の run が「中断（`extraction_snapshot.interrupted`）」で終わっている登録済み world を `{world_id, run_id, op, stop_reason, payload, delete_pending}` で返す。
    最新の run だけを見る（その後に別の run が走っていれば再開済み）。world 行が無い（削除・登録解除済み）ものは含まない。`op` は記録が無ければ None。
    `delete_pending`＝消す仕事の行（`kind='delete'`）が残っているか。
    """
    _ensure()
    with _connect() as c:
        rows = c.execute(
            "SELECT r.version AS world_id, r.id AS run_id, r.extraction_snapshot->>'op' AS op, "
            "r.extraction_snapshot->>'stop_reason' AS stop_reason, r.payload AS payload, "
            "EXISTS (SELECT 1 FROM ingest_replacements d WHERE d.kb_id=%s AND d.world=r.version "
            "        AND d.doc='' AND d.kind='delete') AS delete_pending "
            "FROM (SELECT DISTINCT ON (version) id, version, status, extraction_snapshot, payload "
            "      FROM ingest_runs WHERE kb_id=%s AND version IS NOT NULL ORDER BY version, id DESC) r "
            "JOIN worlds w ON w.kb_id=%s AND w.world_id=r.version "
            "WHERE r.status='failed' AND r.extraction_snapshot->>'interrupted'='true' "
            "ORDER BY r.version", (_KB_ID, _KB_ID, _KB_ID)).fetchall()
    return list(rows)


def get_run_mark(world, run_id) -> dict | None:
    """run 1 件の `id` と `status` だけを引く（履歴を読むほどでない「変わったか」の確認用）。無ければ None。"""
    _ensure()
    with _connect() as c:
        return c.execute("SELECT id, status FROM ingest_runs WHERE kb_id=%s AND version=%s AND id=%s",
                         (_KB_ID, world, run_id)).fetchone()


# 書き換え（`op='llm_rewrite'`）の失敗の回は、その書き換えの最中に受け付けた別の依頼があるあいだ「最新の回」の選び方から外す（履歴には残る）。
# 受け付けた依頼は書き換えの後に動くので、動いている間もその後の結果も、依頼の回を最新として見せる。
_VISIBLE_RUN = ("(NOT (op = 'llm_rewrite' AND EXISTS (SELECT 1 FROM ingest_runs a WHERE a.kb_id = ingest_runs.kb_id "
                "AND a.version = ingest_runs.version AND a.op IS DISTINCT FROM 'llm_rewrite' AND a.id < ingest_runs.id "
                "AND a.created_at >= (ingest_runs.extraction_snapshot->>'started_at')::timestamptz)))")


_FLAG_REASONS_ALWAYS_SHOWN = ("plugin_failed", "rebind_failed_rolled_back", "rebind_rollback_failed")


def get_latest_run_status(world, flags_limit: int) -> dict | None:
    """最新 run（成否問わず）1件を、状態画面に要る値だけに絞って引く。`extraction_snapshot.flags`（文書ごとの注意で数万件になりうる）は Python へ持ち込まず、
    DB 側で数える・先頭だけ取る。返す値: `id`/`status`/`progress`、`extraction_snapshot`（`flags` を除いた残り）、`flags_total`、`flags_head`（先頭 `flags_limit` 件）、
    `flag_counts`（`always_shown`＝先頭の外でも画面に出す reason、`unparsed_syntax`/`unparsed_oversize`/`mention_unreadable`/`md_failed_many`＝全件からの集計）。
    """
    _ensure()
    with _connect() as c:
        row = c.execute(
            "WITH r AS (SELECT id, status, progress, extraction_snapshot AS es FROM ingest_runs "
            f"           WHERE kb_id=%s AND version=%s AND {_VISIBLE_RUN} ORDER BY id DESC LIMIT 1), "
            "fl AS (SELECT f, o FROM r, jsonb_array_elements(CASE WHEN jsonb_typeof(r.es->'flags')='array' "
            "                 THEN r.es->'flags' ELSE '[]'::jsonb END) WITH ORDINALITY AS t(f, o)) "
            "SELECT r.id, r.status, r.progress, "
            "  CASE WHEN jsonb_typeof(r.es)='object' THEN r.es - 'flags' END AS extraction_snapshot, "
            "  (SELECT count(*) FROM fl) AS flags_total, "
            "  (SELECT COALESCE(jsonb_agg(f ORDER BY o), '[]'::jsonb) FROM fl WHERE o <= %s) AS flags_head, "
            "  (SELECT COALESCE(array_agg(DISTINCT f->>'reason'), '{}') FROM fl "
            "    WHERE f->>'reason' = ANY(%s)) AS always_shown, "
            "  (SELECT count(DISTINCT COALESCE(f->'from', 'null'::jsonb)) FROM fl "
            "    WHERE f->>'reason' = 'source_not_registered') AS unparsed_syntax, "
            "  (SELECT count(DISTINCT COALESCE(f->'from', 'null'::jsonb)) FROM fl "
            "    WHERE f->>'reason' = 'dropped_syntax' AND f->>'why' = 'size_exceeded') AS unparsed_oversize, "
            "  (SELECT count(*) FROM fl WHERE f->>'reason' = 'unreadable_mention_doc') AS mention_unreadable, "
            "  (SELECT COALESCE(sum(CASE WHEN jsonb_typeof(f->'count')='number' THEN (f->>'count')::numeric "
            "                            ELSE 0 END), 0) FROM fl "
            "    WHERE f->'many' = 'true'::jsonb AND starts_with(f->>'reason', 'office_md:derived_partial')) "
            "    AS md_failed_many "
            "FROM r", (_KB_ID, world, flags_limit, list(_FLAG_REASONS_ALWAYS_SHOWN))).fetchone()
    if row is None:
        return None
    md_many = row["md_failed_many"]
    return {"id": row["id"], "status": row["status"], "progress": row["progress"],
            "extraction_snapshot": row["extraction_snapshot"],
            "flags_total": row["flags_total"], "flags_head": row["flags_head"],
            "flag_counts": {"always_shown": list(row["always_shown"]),
                            "unparsed_syntax": row["unparsed_syntax"],
                            "unparsed_oversize": row["unparsed_oversize"],
                            "mention_unreadable": row["mention_unreadable"],
                            "md_failed_many": int(md_many) if md_many == int(md_many) else float(md_many)}}


def get_latest_terminal_run_failure(world, flags_limit: int) -> dict | None:
    """実行中・待機中を除く最新 run の `id`/`status`/`flags_head` を引く。`flags_head` は `status='failed'` のときだけ、注意・停止の flag（`action` が `warn`/`blocked`）の先頭 `flags_limit` 件（それ以外は空）。
    次の取り込みが走っている間も、直前の失敗の理由を出し続けるための読み取り。`flags` 全件は Python へ持ち込まない。
    """
    _ensure()
    with _connect() as c:
        row = c.execute(
            "WITH r AS (SELECT id, status, extraction_snapshot->'flags' AS fl FROM ingest_runs "
            f"           WHERE kb_id=%s AND version=%s AND status NOT IN ('queued','extracting') AND {_VISIBLE_RUN} "
            "           ORDER BY id DESC LIMIT 1) "
            "SELECT r.id, r.status, CASE WHEN r.status='failed' THEN "
            "  (SELECT COALESCE(jsonb_agg(s.f ORDER BY s.o), '[]'::jsonb) FROM ("
            "     SELECT f, o FROM jsonb_array_elements(CASE WHEN jsonb_typeof(r.fl)='array' "
            "                        THEN r.fl ELSE '[]'::jsonb END) WITH ORDINALITY AS t(f, o) "
            "     WHERE f->>'action' IN ('warn','blocked') ORDER BY o LIMIT %s) s) "
            "  ELSE '[]'::jsonb END AS flags_head FROM r", (_KB_ID, world, flags_limit)).fetchone()
    if row is None:
        return None
    return {"id": row["id"], "status": row["status"], "flags_head": row["flags_head"]}


def get_latest_run_progress(world, *, connect_timeout: float | None = None,
                            statement_timeout_ms: int | None = None) -> dict | None:
    """最新 run（成否問わず）1件の `status`/`progress`/`created_at` だけを引く（状態コマンド専用・`extraction_snapshot` と `source_doc_ids` を読まない）。
    `connect_timeout`/`statement_timeout_ms` は `get_latest_completed_run_at` と同じ方式。
    """
    _ensure_unless_bounded(connect_timeout, statement_timeout_ms)
    with _connect_bounded(connect_timeout, statement_timeout_ms) as c:
        return c.execute(
            "SELECT status, progress, created_at FROM ingest_runs "
            f"WHERE kb_id=%s AND version=%s AND {_VISIBLE_RUN} ORDER BY id DESC LIMIT 1", (_KB_ID, world)).fetchone()


def get_last_finished_run_brief(world, classified_reasons=(), classified_prefixes=(), *,
                                connect_timeout: float | None = None,
                                statement_timeout_ms: int | None = None) -> dict | None:
    """実行中・待機中を除く最新 run の `status`/`created_at` と、失敗の理由の判定に要る値だけを引く（状態コマンド専用）。
    `status='failed'` のときだけ `snapshot` を持つ（`stop_reason`/`interrupted`/`flags`）。`flags` は全件を走査したうえで、`classified_reasons`（完全一致）か `classified_prefixes`（前方一致）に当たる最初の reason、無ければ最初の reason を1つだけ `{"reason": …}` で返す（reason が無ければ空）。
    スナップショットがオブジェクトでなければ `snapshot` は None、`flags` が配列でなければ `snapshot` に `flags` キーを持たない。数万件の flags と `source_doc_ids` は Python へ持ち込まない。
    """
    _ensure_unless_bounded(connect_timeout, statement_timeout_ms)
    with _connect_bounded(connect_timeout, statement_timeout_ms) as c:
        row = c.execute(
            "WITH r AS (SELECT status, created_at, "
            "  CASE WHEN status='failed' AND jsonb_typeof(extraction_snapshot)='object' "
            "       THEN extraction_snapshot END AS es "
            f"  FROM ingest_runs WHERE kb_id=%s AND version=%s AND status NOT IN ('queued','extracting') AND {_VISIBLE_RUN} "
            "  ORDER BY id DESC LIMIT 1), "
            "fl AS (SELECT t.f->>'reason' AS reason, t.o FROM r, "
            "  jsonb_array_elements(CASE WHEN jsonb_typeof(r.es->'flags')='array' "
            "                       THEN r.es->'flags' ELSE '[]'::jsonb END) WITH ORDINALITY AS t(f, o) "
            "  WHERE jsonb_typeof(t.f)='object' AND jsonb_typeof(t.f->'reason')='string') "
            "SELECT r.status, r.created_at, r.es IS NOT NULL AS has_snapshot, "
            "  r.es->'stop_reason' AS stop_reason, r.es->'interrupted' AS interrupted, "
            "  COALESCE(jsonb_typeof(r.es->'flags')='array', false) AS has_flags, "
            "  (SELECT reason FROM fl WHERE reason = ANY(%s::text[]) "
            "     OR EXISTS (SELECT 1 FROM unnest(%s::text[]) AS p WHERE starts_with(fl.reason, p)) "
            "   ORDER BY o LIMIT 1) AS classified_reason, "
            "  (SELECT reason FROM fl ORDER BY o LIMIT 1) AS first_reason "
            "FROM r",
            (_KB_ID, world, list(classified_reasons), list(classified_prefixes))).fetchone()
    if row is None:
        return None
    snapshot = None
    if row["has_snapshot"]:
        snapshot = {"stop_reason": row["stop_reason"], "interrupted": row["interrupted"]}
        if row["has_flags"]:
            reason = row["classified_reason"] if row["classified_reason"] is not None else row["first_reason"]
            snapshot["flags"] = [] if reason is None else [{"reason": reason}]
    return {"status": row["status"], "created_at": row["created_at"], "snapshot": snapshot}


def get_latest_published_run_summary(world) -> dict | None:
    """最新の反映済み（`published_at IS NOT NULL`）run 1件の `published_snapshot` の `nodes`/`edges` と `created_at`。graph（Neo4j）件数専用で、ES は `get_latest_es_run_summary` を使う。
    直近の run が失敗していても Neo4j は直前の成功時点のままなので、これが現在の Neo4j の内容に最も近い。ES 段に触れていない run も拾いうるため ES 件数には流用しない。
    JSONB は丸ごと取らず必要なキーだけ DB 側で取り出す。
    """
    _ensure()
    with _connect() as c:
        row = c.execute(
            "SELECT published_snapshot->'nodes' AS nodes, published_snapshot->'edges' AS edges, created_at "
            "FROM ingest_runs "
            "WHERE kb_id=%s AND version=%s AND published_at IS NOT NULL ORDER BY id DESC LIMIT 1",
            (_KB_ID, world)).fetchone()
    if row is None:
        return None
    return {"published_snapshot": {k: row[k] for k in ("nodes", "edges") if row[k] is not None},
            "created_at": row["created_at"]}


def get_latest_completed_run_at(world, *, connect_timeout: float | None = None,
                                statement_timeout_ms: int | None = None):
    """正常終了（`auto_published`/`auto_published_with_flags`）で反映した最新 run の `published_at`。無ければ None。
    `connect_timeout`/`statement_timeout_ms` を渡すと、プールを使わない専用接続で読み、サーバー側の `statement_timeout` で打ち切る。
    """
    _ensure_unless_bounded(connect_timeout, statement_timeout_ms)
    with _connect_bounded(connect_timeout, statement_timeout_ms) as c:
        row = c.execute(
            "SELECT published_at FROM ingest_runs "
            "WHERE kb_id=%s AND version=%s AND status IN ('auto_published','auto_published_with_flags') "
            "AND published_at IS NOT NULL ORDER BY id DESC LIMIT 1",
            (_KB_ID, world)).fetchone()
    return row["published_at"] if row else None


def get_latest_es_run_summary(world) -> dict | None:
    """ES 反映を実際に試みた（`published_at IS NOT NULL` かつ `extraction_snapshot` に `es` キーがある）最新 run 1件の `extraction_snapshot.es` と `created_at`（`extraction_snapshot` は `es` だけを持つ）。
    `get_latest_published_run_summary`（Neo4j の完了境界）とは別の境界で、ES 段まで到達した run だけに絞る。
    """
    _ensure()
    with _connect() as c:
        row = c.execute(
            "SELECT extraction_snapshot->'es' AS es, created_at FROM ingest_runs "
            "WHERE kb_id=%s AND version=%s AND published_at IS NOT NULL AND extraction_snapshot ? 'es' "
            "ORDER BY id DESC LIMIT 1",
            (_KB_ID, world)).fetchone()
    if row is None:
        return None
    return {"extraction_snapshot": {"es": row["es"]}, "created_at": row["created_at"]}


def get_recent_es_attempts(world, limit: int = 200) -> list[dict]:
    """ES 段まで到達した直近の run（`extraction_snapshot` に `es` キーがある・反映済みかは問わない）の
    `es` 記録を新しい順に返す。**画面の全文検索の状態判定専用**——資料が変わらない経路で再索引に
    失敗した run は `published_at` を持たないが、直近の失敗としてここには含める
    （件数表示は `get_latest_es_run_summary` を使う）。"""
    _ensure()
    with _connect() as c:
        rows = c.execute(
            "SELECT extraction_snapshot->'es' AS es FROM ingest_runs "
            "WHERE kb_id=%s AND version=%s AND extraction_snapshot ? 'es' "
            "ORDER BY id DESC LIMIT %s", (_KB_ID, world, limit)).fetchall()
    return [r["es"] for r in rows if isinstance(r.get("es"), dict)]


def get_latest_es_success(world) -> dict | None:
    """ES 段まで到達した run のうち、成功（`available` が真・`error` 無し）の `es` 記録の最新 1 件。無ければ None。"""
    _ensure()
    with _connect() as c:
        row = c.execute(
            "SELECT extraction_snapshot->'es' AS es FROM ingest_runs "
            "WHERE kb_id=%s AND version=%s AND extraction_snapshot->'es'->'available' = 'true'::jsonb "
            "AND COALESCE(extraction_snapshot->'es'->>'error', '') = '' "
            "ORDER BY id DESC LIMIT 1", (_KB_ID, world)).fetchone()
    es = row["es"] if row else None
    return es if isinstance(es, dict) else None
