"""取り込み依頼の受付・待ち行列の管理。"""
from __future__ import annotations

from psycopg.types.json import Json

from .db import _KB_ID, _connect, _ensure
from .replace_rows import RUN_NS


_CLOSE_DEAD_SQL = (
    "WITH cand AS MATERIALIZED (SELECT id FROM ingest_runs WHERE kb_id=%s AND status='extracting' "
    "  AND claimed_by IS NOT NULL AND {scope}) "
    "UPDATE ingest_runs r SET status='failed', "
    "  extraction_snapshot=COALESCE(r.extraction_snapshot, '{{}}'::jsonb) || '{{\"interrupted\": true}}'::jsonb "
    "FROM cand WHERE r.id=cand.id AND r.status='extracting' AND pg_try_advisory_xact_lock(%s, r.id) "
    "RETURNING r.id")


def close_dead_extracting(world, conn=None, *, keys=()) -> list:
    """持ち主の居ない `extracting` の回を `failed`（中断）で閉じ、閉じた id を返す。拾われた回（`claimed_by`）だけが対象で、回の lock が取れたもの（持ち主が居ない）だけを閉じる。
    動いている回は lock を持たれているので閉じない。`keys`＝同時に 1 つしか動かさない単位（`enqueue_ingest_run` の `keys`）も対象にする。
    `conn` を渡すと、その接続のトランザクションの中で閉じる（`enqueue_ingest_run` が使う）。
    """
    q = _CLOSE_DEAD_SQL.format(scope="(version = ANY(%s) OR arb_keys && %s)")
    ks = list(dict.fromkeys([world, *keys]))
    args = (_KB_ID, ks, ks, RUN_NS)
    if conn is not None:
        return [r["id"] for r in conn.execute(q, args).fetchall()]
    _ensure()
    with _connect() as c:
        return [r["id"] for r in c.execute(q, args).fetchall()]


_ENQUEUE_LOCK_KEY = 0x5348_4552_5041_0001   # 依頼の受付（合流／衝突の判定→INSERT）を直列化する advisory lock の鍵
ACTIVE_STATUSES = ("queued", "extracting")


def _embedding_payload(c, world, op, payload):
    """削除に成功するまで、個別の操作や自動更新でも管理者の延期指定を守る。"""
    if op == "delete" or payload.get("embedding"):
        return payload
    previous = c.execute(
        "SELECT payload->>'embedding' AS choice FROM ingest_runs "
        "WHERE kb_id=%s AND version=%s AND (op IN ('register','refresh') "
        "OR (op='delete' AND status='auto_published')) "
        "AND (payload->>'embedding' IS DISTINCT FROM 'fill' OR status='auto_published') "
        "ORDER BY id DESC LIMIT 1", (_KB_ID, world)).fetchone()
    options = dict(payload)
    inherit = options.pop("inherit_embedding", False)
    if previous and previous["choice"] == "defer":
        if inherit or op not in ("register", "refresh", "rerun"):
            options["embedding"] = "defer"
        elif not options.get("confirm_cost"):
            from sherpa.embedding_choice import CostConfirmationRequired
            raise CostConfirmationRequired("埋め込みの費用を確認してください。登録済みの場合は通常の取り込みから実行してください。")
    return options


def enqueue_ingest_run(world, op, payload, fingerprint, app_version, *, keys=(), created_by="admin",
                       progress=None) -> tuple[str, dict]:
    """取り込みの依頼を `status='queued'` の 1 行として積む（受付は O(1)・処理はワーカーが拾ってから始まる）。
    `keys`＝同時に 1 つしか動かさない単位（資料フォルダ ID と、必要なら新規登録の枠など）。同じ単位に queued/extracting の行が
    あるとき、`op`/`fingerprint` が一致すれば積まずに `("joined", 既存行)`、違えば `("conflict", 既存行)`。無ければ `("created", 新しい行)`。
    判定と INSERT は同じトランザクションの advisory lock で直列化する（同時の受付が 2 本とも通らない）。
    """
    from sherpa.update_wait import check_admission
    _ensure()
    keys = list(dict.fromkeys([world, *keys]))
    with _connect() as c:
        c.execute("SELECT pg_advisory_xact_lock(%s)", (_ENQUEUE_LOCK_KEY,))
        check_admission(c)
        close_dead_extracting(world, c, keys=keys)   # 持ち主の居ない回に合流して、依頼が空振りしないようにする
        existing = c.execute(
            "SELECT id, version, status, COALESCE(op, extraction_snapshot->>'op') AS op, fingerprint "
            "FROM ingest_runs WHERE kb_id=%s AND status IN ('queued','extracting') "
            "  AND (version = ANY(%s) OR arb_keys && %s) ORDER BY id DESC LIMIT 1",
            (_KB_ID, keys, keys)).fetchone()
        if existing is not None:
            same = existing["op"] == op and existing["fingerprint"] == fingerprint
            return ("joined" if same else "conflict"), existing
        payload = _embedding_payload(c, world, op, payload or {})
        row = c.execute(
            "INSERT INTO ingest_runs (kb_id, version, layer, status, progress, created_by, op, payload, "
            "  fingerprint, app_version, arb_keys) "
            "VALUES (%s,%s,'version','queued',%s,%s,%s,%s,%s,%s,%s) "
            "RETURNING id, version, status, op, fingerprint",
            (_KB_ID, world, Json(progress) if progress is not None else None, created_by, op,
             Json(payload or {}), fingerprint, app_version, keys)).fetchone()
        return "created", row


def restamp_queued_runs(app_version) -> list:
    """拾われていない依頼（queued）の版を `app_version` に付け替え、付け替えた run の id 一覧を返す。Web アプリの起動時に呼ぶ（前の版の Web アプリが積んだ依頼を、今の版のワーカーが拾えるようにする）。"""
    _ensure()
    with _connect() as c:
        rows = c.execute(
            "UPDATE ingest_runs SET app_version=%s WHERE kb_id=%s AND status='queued' "
            "  AND app_version IS DISTINCT FROM %s RETURNING id", (app_version, _KB_ID, app_version)).fetchall()
    return [r["id"] for r in rows]


def count_queued_runs(app_version) -> tuple[int, int]:
    """待ちの依頼の数 `(自分と同じ版, 違う版)`。違う版だけが残っているワーカーは `waiting_version` で待つ。"""
    _ensure()
    with _connect() as c:
        row = c.execute(
            "SELECT count(*) FILTER (WHERE app_version IS NOT DISTINCT FROM %s) AS same, "
            "       count(*) FILTER (WHERE app_version IS DISTINCT FROM %s) AS other "
            "FROM ingest_runs WHERE kb_id=%s AND status='queued'",
            (app_version, app_version, _KB_ID)).fetchone()
    return int(row["same"]), int(row["other"])


def list_claimants_of_extracting_runs() -> list[str]:
    """`extracting` の行を拾っているワーカーの ID 一覧（生死の判定は呼び出し側）。"""
    _ensure()
    with _connect() as c:
        rows = c.execute(
            "SELECT DISTINCT claimed_by FROM ingest_runs "
            "WHERE kb_id=%s AND status='extracting' AND claimed_by IS NOT NULL", (_KB_ID,)).fetchall()
    return [r["claimed_by"] for r in rows]
