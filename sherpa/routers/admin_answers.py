"""管理者用の回答履歴。個人領域を含む会話は本文の検索・表示・出力からも外す。"""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Request, Response

from sherpa import answer_shape, store, tool_names
from sherpa.deps import _current_user, _require_admin
from sherpa.parts.read.kb_tools import base as kb_text
from sherpa.store.db import _connect, _ensure

router = APIRouter()
_JST = ZoneInfo("Asia/Tokyo")
_SORT = {"id": "message_id", "date": "created_at", "user": "user_id", "model": "model",
         "duration": "duration_ms", "tools": "tool_calls_total", "compressed": "compactions_total"}
_STOP = """(t.stop_kind='stopped_by_user' OR t.completion='stopped'
 OR m.answer->>'stopped_by_user'='true' OR stopped.at IS NOT NULL)"""
_FIELDS = f"""
SELECT t.message_id,t.created_at,t.user_id,t.model,t.provider,
 CASE WHEN {_STOP} THEN 'stopped_by_user' ELSE t.stop_kind END AS stop_kind,t.duration_ms,t.codex_error_code,
 t.tool_calls_total,t.compactions_total,t.api_rounds_total,t.sources_count,t.input_tokens,t.output_tokens,
 t.cached_input_tokens,t.reasoning_output_tokens,t.phase_prepare_ms,t.phase_agent_ms,t.phase_post_ms,
 t.auto_continues,t.search_truncated,t.depth_profile,t.reasoning,
 f.rating, f.tags, f.comment, q.content AS question, m.content AS answer,
 (SELECT sum(ts.errors)::bigint FROM turn_tool_stats ts WHERE ts.message_id=t.message_id) AS tool_errors
"""
_FROM = """
FROM turn_metrics t
JOIN conversations c ON c.id=t.conversation_id AND c.deleted_at IS NULL AND c.origin='own'
JOIN messages m ON m.id=t.message_id AND m.role='assistant' AND m.conversation_id=c.id
JOIN messages q ON q.id=t.user_message_id AND q.role='user' AND q.conversation_id=c.id
LEFT JOIN message_feedback f ON f.message_id=m.id AND f.user_id=c.user_id
LEFT JOIN LATERAL (
 SELECT created_at AS at FROM audit_log WHERE action='chat.turn' AND detail->>'stopped'='true'
 AND detail->>'message_id_assistant'=t.message_id::text ORDER BY created_at DESC LIMIT 1
) stopped ON true
WHERE NOT (t.personal OR c.contains_personal_workspace OR m.personal OR q.personal)
AND c.user_id=t.user_id
"""
_ERROR_FIELDS = """
SELECT t.message_id,t.created_at,t.provider,t.model,t.stop_kind,t.codex_error_code,t.completion
"""
_ERROR_CONDITION = """
 AND """ + _STOP + """ IS NOT TRUE
 AND (t.completion='failed' OR t.lens IN ('error','interrupted') OR t.stop_kind IN ('timeout','transport_error','codex_silent')
      OR (NULLIF(t.codex_error_code,'') IS NOT NULL AND t.stop_kind IS DISTINCT FROM 'completed'
          AND t.completion IS DISTINCT FROM 'complete'))
"""
_TOOL_FIELDS = """
 ,stopped.at AS stop_logged_at,
 t.notice_kinds,t.activity_json->'agents' AS agents,m.answer->'notices' AS notices,
 CASE WHEN jsonb_typeof(m.answer->'body')='string' THEN m.answer->>'body' END AS saved_body,
 t.completion,t.opened_docs_count,t.opened_unknown,t.call_log_missing,
 (SELECT jsonb_agg(jsonb_build_object('tool',s.tool,'source',s.source,'calls',s.calls,'found',s.found,
                                      'ms',s.ms,'errors',s.errors,'truncated',s.truncated)
                   ORDER BY s.source,s.tool)
  FROM (
    SELECT tool,'calls' AS source,sum(calls) calls,sum(found) found,sum(ms) ms,sum(errors) errors,sum(truncated) truncated
    FROM turn_call_stats WHERE message_id=t.message_id GROUP BY tool
    UNION ALL
    SELECT tool,'activity',sum(calls),NULL,
           CASE WHEN count(ms)=count(*) THEN sum(ms) END,
           CASE WHEN count(errors)=count(*) THEN sum(errors) END,
           CASE WHEN count(truncated)=count(*) THEN sum(truncated) END
    FROM turn_tool_stats WHERE message_id=t.message_id GROUP BY tool
  ) s) AS tools
"""
_SQL = _FIELDS + _TOOL_FIELDS + _FROM
_VISIBLE_TOOLS = (set(tool_names.PUBLISHED_TOOLS) - {"personal_read", "personal_search"}) | {
    "view_image", "exec", "exec_command", "local_shell", "shell", "write_stdin",
}


def _visible_tools(rows):
    out = []
    for row in rows or []:
        name = row["tool"].removeprefix(tool_names.PREFIX).removeprefix("mcp__sherpa__")
        if name in _VISIBLE_TOOLS:
            out.append({**row, "tool": name})
    return out


def _clean(row):
    return kb_text._redact_deep(dict(row))


def _detail(row):
    agents = row.pop("agents", None)
    row["compaction_rounds"] = [
        [n for n in a["compactions"] if type(n) is int and n > 0]
        for a in agents or [] if isinstance(a, dict) and isinstance(a.get("compactions"), list)]
    row["signals"] = [k for k in row.pop("notice_kinds", None) or [] if k in {
        "resume_restarted", "listing_failed", "created_files_failed", "investigation_record_failed",
        "coverage_write_failed", "run_files_failed", "marp_failed", "sources_unverified",
        "no_sources", "graph_degraded", "recovered_error", "session_unsaved", "stats_unsaved"}]
    row["tools"] = _visible_tools(row.get("tools"))
    notices = row.pop("notices", None)
    if row.get("stop_kind") == "stopped_by_user":
        if isinstance(notices, list):
            row["shutdown"] = any(isinstance(n, dict) and n.get("kind") == "stopped"
                                  and n.get("text") == answer_shape.SHUTDOWN_STOPPED_NOTICE for n in notices)
    elif row.get("completion") != "partial" and row.get("stop_kind") != "codex_partial":
        row.pop("saved_body", None)
    return _clean(row)


def _safe_cell(v):
    if isinstance(v, list):
        v = ", ".join(v)
    if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + v
    return v


def _download(rows, fmt):
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        if rows:
            writer.writerow(rows[0].keys())
        writer.writerows([_safe_cell(v) for v in r.values()] for r in rows)
        data = "\ufeff" + buf.getvalue()
    else:
        data = "".join(json.dumps(r, ensure_ascii=False, default=str)+"\n" for r in rows)
    return Response(data, media_type="text/csv" if fmt == "csv" else "application/x-ndjson",
                    headers={"Content-Disposition": f'attachment; filename="answers.{fmt}"', "Cache-Control": "no-store"})


def period(start, end):
    today = datetime.now(_JST).date()
    end = end or today
    start = start or end - timedelta(days=min(29, end.toordinal()-1))
    if end < start or (end - start).days >= 366 or end == date.max:
        raise HTTPException(422, "開始日から終了日までを366日以内で指定してください。")
    return datetime.combine(start, time.min, _JST), datetime.combine(end + timedelta(days=1), time.min, _JST)


@router.get("/admin/answers")
def answers(request: Request, response: Response, start: date | None = None, end: date | None = None,
            query: str = Query("", max_length=200), user: str = Query("", max_length=150),
            model: str = Query("", max_length=200), state: str = Query("", max_length=60),
            rating: Literal["all", "up", "down", "none", "rated"] = "all", tag: str = Query("", max_length=100),
            sort: str = "date", direction: Literal["asc", "desc"] = "desc",
            offset: int = Query(0, ge=0, le=1000000), fmt: Literal["json", "csv", "jsonl", "route"] = "json"):
    actor = _current_user(request)
    _require_admin(actor)
    if fmt == "route":
        from . import ops_trace

        if not re.fullmatch(r"A-[1-9][0-9]{0,17}", query):
            raise HTTPException(422, "回答 ID を指定してください。")
        response.headers["Cache-Control"] = "no-store"
        view = ops_trace.answer_view(int(query[2:]), actor)
        store.audit(actor["uid"], "admin.answers_viewed", "answers", None,
                    detail={"count": int("error" not in view), "format": fmt}, outcome="success", severity="critical")
        return _clean(view)
    if sort not in _SORT:
        raise HTTPException(422, "並べ替えの項目を確認してください。")
    start_at, end_at = period(start, end)
    missing = (state == "stopped_by_user" and fmt == "json" and not offset and not model
               and not tag and rating in ("all", "none"))
    incidents = state == "errors"
    summary = incidents and not query and fmt == "json"
    fields = _ERROR_FIELDS if summary else _FIELDS + (_TOOL_FIELDS if fmt == "json" else "")
    sql = fields + _FROM + " AND t.created_at >= %s AND t.created_at < %s"
    if incidents:
        sql += _ERROR_CONDITION
        state = ""
    args = [start_at, end_at]
    if state == "stopped_by_user":
        sql += " AND " + _STOP
        state = ""
    elif state:
        sql += " AND " + _STOP + " IS NOT TRUE"
    for name, value in [("user_id", user), ("model", model), ("stop_kind", state)]:
        if value:
            sql += f" AND t.{name}=%s"
            args.append(value)
    if tag:
        sql += " AND %s=ANY(f.tags)"
        args.append(tag)
    if rating in ("up", "down"):
        sql += " AND f.rating=%s"
        args.append(rating)
    elif rating == "none":
        sql += " AND f.rating IS NULL"
    elif rating == "rated":
        sql += " AND f.rating IS NOT NULL"
    if incidents and query.startswith("A-"):
        sql += " AND t.message_id::text=%s"
        args.append(query[2:])
    elif query:
        sql += (" AND (strpos(lower(q.content),lower(%s))>0 OR strpos(lower(m.content),lower(%s))>0"
                " OR t.message_id::text=%s)")
        args += [query, query, query.removeprefix("A-")]
    cap = 500 if summary else 50 if fmt == "json" else 2000
    sql += f" ORDER BY t.{_SORT[sort]} {direction} NULLS LAST, t.message_id DESC LIMIT %s OFFSET %s"
    _ensure()
    with _connect() as conn:
        conn.execute("SET LOCAL statement_timeout='10s'")
        rows = conn.execute(sql, (*args, cap + 1, offset if fmt == "json" else 0)).fetchall()
        unsaved = conn.execute("""
            SELECT a.created_at AS stop_logged_at,c.user_id,q.content AS question
            FROM audit_log a
            JOIN conversations c ON a.resource_id='conv:'||c.id::text AND a.actor_user_id=c.user_id
            JOIN messages q ON q.conversation_id=c.id AND q.id::text=a.detail->>'message_id_user'
            WHERE a.action='chat.turn' AND a.detail->>'stopped'='true' AND a.detail->>'message_id_assistant' IS NULL
              AND a.created_at >= %s AND a.created_at < %s AND c.deleted_at IS NULL AND c.origin='own'
              AND NOT c.contains_personal_workspace AND NOT q.personal AND q.role='user'
              AND a.detail->>'personal'='false' AND (%s='' OR c.user_id=%s)
              AND strpos(lower(q.content),lower(%s))>0
            ORDER BY a.created_at DESC,a.id DESC LIMIT 50
        """, (start_at, end_at, user, user, query)).fetchall() if missing else []
    if fmt != "json" and len(rows) > cap:
        raise HTTPException(422, "2,000 件を超えています。期間か条件を絞ってください。")
    store.audit(actor["uid"], "admin.answers_viewed", "answers", None,
                detail={"count": min(len(rows), cap), "unsaved": len(unsaved), "format": fmt}, outcome="success", severity="critical")
    project = _detail if fmt == "json" and not summary else _clean
    items = [project(row) for row in rows[:cap]]
    response.headers["Cache-Control"] = "no-store"
    if fmt != "json":
        return _download(items, fmt)
    return {"items": items, "more": len(rows) > cap, "unsaved": [_clean(r) for r in unsaved]}
