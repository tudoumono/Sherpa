"""見本専用の依頼枠。通常の資料・OCR予約・結果キャッシュには接続しない。"""
from __future__ import annotations

from psycopg.types.json import Json

from .db import _connect, _connect_bounded

PLUGIN_PREFIX = "plugins:"


def submit(request_id, kind, profile, seconds):
    with _connect_bounded(2, 1500) as conn:
        return conn.execute(
            "INSERT INTO worker_diagnostic (request_id,kind,profile,expires) "
            "VALUES (%s,%s,%s,now()+%s*interval '1 second') "
            "ON CONFLICT (kind) DO UPDATE SET request_id=excluded.request_id, "
            "profile=excluded.profile, expires=excluded.expires, claimed=false, result=NULL "
            "WHERE worker_diagnostic.expires<=now() RETURNING kind",
            (request_id, kind, profile, seconds),
        ).fetchone() is not None


def claim(profile):
    with _connect() as conn:
        conn.execute("SET LOCAL statement_timeout = '2s'")
        return conn.execute(
            "UPDATE worker_diagnostic SET claimed=true WHERE kind=(SELECT kind FROM worker_diagnostic "
            "WHERE kind IN ('image','pdf') AND NOT claimed AND profile=%s AND expires>now() "
            "ORDER BY expires LIMIT 1 FOR UPDATE SKIP LOCKED) "
            "RETURNING request_id,kind,extract(epoch FROM expires-now()) AS remaining", (profile,),
        ).fetchone()


def read(request_id):
    with _connect_bounded(2, 1500) as conn:
        return conn.execute(
            "SELECT claimed,result FROM worker_diagnostic WHERE request_id=%s AND expires>now()", (request_id,),
        ).fetchone()


def finish(request_id, result):
    with _connect_bounded(2, 1500) as conn:
        conn.execute(
            "UPDATE worker_diagnostic SET result=%s WHERE request_id=%s AND claimed AND expires>now()",
            (Json(result), request_id),
        )


def clear(request_id):
    with _connect_bounded(2, 1500) as conn:
        conn.execute("DELETE FROM worker_diagnostic WHERE request_id=%s", (request_id,))


def reply_to_answer_probe(version):
    """通常の確認には即答し、プラグインの照合だけ受付番号を呼び出し元に返す。"""
    with _connect() as conn:
        conn.execute("SET LOCAL statement_timeout = '250ms'")
        row = conn.execute(
            "UPDATE worker_diagnostic SET claimed=true, "
            "result=CASE WHEN NOT starts_with(request_id,%s) THEN to_jsonb(request_id) END "
            "WHERE kind='answer' AND profile=%s AND NOT claimed AND expires>now() "
            "RETURNING request_id,result IS NULL AS pending", (PLUGIN_PREFIX, version),
        ).fetchone()
    return row["request_id"] if row and row["pending"] else None
