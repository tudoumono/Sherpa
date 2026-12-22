"""運用調査の共有履歴。通常会話のセッションや個人設定を引き継がない。"""
from __future__ import annotations

import logging
import threading
import time
from datetime import UTC, date, datetime

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from psycopg.types.json import Json
from pydantic import BaseModel, ConfigDict, Field

from sherpa import ops_assistant, ops_checks, ops_diagnostics, ops_resources, store
from sherpa.deps import _current_user, _require_admin
from sherpa.parts.read.kb_tools import base as kb_text
from sherpa.store.audit import _audit_insert
from sherpa.store.db import _KB_ID, _connect, _ensure
from sherpa.store.usage_agg import turn_sql

from . import ops_trace
from .admin_answers import _JST, _SQL, _detail, period

router = APIRouter(prefix="/admin/investigations")
_one = threading.Lock()
_log = logging.getLogger("sherpa")


class Rename(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=100)
    revision: int = Field(ge=1)


class Turn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=4000)
    target: str = Field(min_length=64, max_length=64)
    investigation: int | None = Field(None, ge=1)
    revision: int = Field(0, ge=0)
    checks: list[str] = Field(default_factory=list, max_length=24)
    confirm_charge: bool = False


def _admin(request):
    u = _current_user(request)
    _require_admin(u)
    return u["uid"]


def _config():
    try:
        settings = store.get_system_settings(connect_timeout=3, statement_timeout_ms=3000)
        return settings, ops_assistant.destination(settings)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(409, "管理者の接続設定を確認してください。") from e


@router.get("")
def index(request: Request, response: Response, q: str = Query("", max_length=150),
          participant: str = Query("", max_length=150), offset: int = Query(0, ge=0, le=1000000)):
    actor = _admin(request)
    response.headers["Cache-Control"] = "no-store"
    _ensure()
    with _connect() as c:
        rows = c.execute(
            """SELECT id,title,creator,editor,created_at,updated_at,revision,
                      (SELECT substr(t->>'text',greatest(1,strpos(lower(t->>'text'),lower(%s))-30),100)
                       FROM jsonb_array_elements(turns) t
                       WHERE %s<>'' AND strpos(lower(t->>'text'),lower(%s))>0 LIMIT 1) AS excerpt
               FROM ops_investigations
               WHERE (%s='' OR %s=ANY(participants)) AND (strpos(lower(title),lower(%s))>0 OR
                 EXISTS (SELECT FROM jsonb_array_elements(turns) t WHERE strpos(lower(t->>'text'),lower(%s))>0))
               ORDER BY updated_at DESC,id DESC LIMIT 51 OFFSET %s""",
            (q, q, q, participant, participant, q, q, offset)).fetchall()
    store.audit(actor, "admin.ops.list", "investigation", detail={"count": len(rows)})
    try:
        target, problem = _config()[1], None
    except HTTPException as exc:
        target, problem = None, exc.detail
    return {"items": rows[:50], "more": len(rows)>50, "destination": target, "problem": problem,
            "checks": ops_checks.investigation_checks(ops_checks.catalog())}


def _get(i):
    with _connect() as c:
        row = c.execute("SELECT * FROM ops_investigations WHERE id=%s", (i,)).fetchone()
    if not row:
        raise HTTPException(404, "調査がありません。")
    return row


@router.get("/{investigation}")
def detail(investigation: int, request: Request, response: Response):
    actor = _admin(request)
    response.headers["Cache-Control"] = "no-store"
    row = _get(investigation)
    ops_trace.decorate(row["turns"], actor)
    store.audit(actor, "admin.ops.view", "investigation", str(investigation))
    return row


@router.patch("/{investigation}")
def rename(investigation: int, body: Rename, request: Request):
    actor = _admin(request)
    title = kb_text._redact(body.title.strip())
    if not title:
        raise HTTPException(422, "調査名を入力してください。")
    with _connect() as c:
        row = c.execute(
            "UPDATE ops_investigations SET title=%s,editor=%s,updated_at=now(),revision=revision+1,"
            "participants=CASE WHEN %s=ANY(participants) THEN participants ELSE array_append(participants,%s) END "
            "WHERE id=%s AND revision=%s RETURNING revision",
            (title, actor, actor, actor, investigation, body.revision)).fetchone()
        if not row:
            raise HTTPException(409, "最新の調査を開き直してください。")
        _audit_insert(c, actor, "admin.ops.rename", "investigation", str(investigation))
    return row


def _period(spec):
    return period(*(date.fromisoformat(spec[k]) if spec.get(k) else None for k in ("start", "end")))


def _usage(spec):
    try:
        start, end = _period(spec)
    except (ValueError, TypeError):
        return {"error": "日付を確認してください。"}
    uid = str(spec.get("user") or "")
    with _connect() as c:
        c.execute("SET LOCAL statement_timeout='5s'")
        turn_sql._build_usage_tokens(c, start, end, include_unmetered=True)
        rows = c.execute("""
        WITH events AS (
          SELECT user_id,provider,model,'chat' AS kind,input AS input_tokens,output AS output_tokens,
                 cached_input AS cached_input_tokens,reasoning_output AS reasoning_output_tokens,calls FROM usage_tokens
          UNION ALL
          SELECT user_id,provider,model,kind,input_tokens,output_tokens,cached_input_tokens,reasoning_output_tokens,calls
          FROM usage_events WHERE ts >= %s AND ts < %s AND kind NOT IN ('chat-round','chat-deleted')
        )
        SELECT provider, model, kind, sum(calls) calls, sum(input_tokens) inputs, sum(output_tokens) outputs,
               sum(cached_input_tokens) cached_included, sum(reasoning_output_tokens) reasoning_included,
               count(*) FILTER (WHERE input_tokens IS NULL OR (kind <> 'embed' AND output_tokens IS NULL)) incomplete_rows
        FROM events WHERE (%s='' OR user_id=%s) GROUP BY provider,model,kind ORDER BY kind,model LIMIT 101
        """, (start,end,uid,uid)).fetchall()
    return {"from": start, "until": end, "user": uid or None, "rows": rows[:100], "partial": len(rows)>100,
            "amount": None, "note": "計測済みの合計。キャッシュ、推論は内数。未計測ありの場合は総量不明。請求額・単価は未取得。"}


def _summary(run):
    return {"run_id": run.get("run_id"), "at": run.get("started_at"), "settings_changed": run.get("settings_changed"), "results": [
        {k: row.get(k) for k in ("id", "status", "elapsed_ms", "failed_stage", "path")} for row in run.get("results", [])]}


def _embedding(spec):
    run = "" if spec.get("id") is None else str(spec["id"])
    key = "" if spec.get("embedding_id") is None else str(spec["embedding_id"]).lower()
    if run and (not run.isascii() or not run.isdigit() or len(run)>18):
        return {"error": "取り込み ID を確認してください。"}
    if key and (len(key)!=32 or any(c not in "0123456789abcdef" for c in key)):
        return {"error": "埋め込み実行 ID を確認してください。"}
    try:
        start, end = _period(spec) if spec.get("start") or spec.get("end") or not (run or key) else (None, None)
    except (ValueError, TypeError):
        return {"error": "日付を確認してください。"}
    sql = """ FROM usage_events WHERE kind='embed' AND meta->>'ingest_run_id' IS NOT NULL"""
    args = []
    if start:
        sql += " AND ts >= %s AND ts < %s"
        args.extend([start, end])
    if run:
        sql += " AND meta->>'ingest_run_id'=%s"
        args.append(run)
    if key:
        sql += " AND meta->>'embedding_id'=%s"
        args.append(key)
    with _connect() as c:
        c.execute("SET LOCAL statement_timeout='5s'")
        rows = c.execute("""
            SELECT ts,provider,model,meta->>'ingest_run_id' AS ingest_run_id,meta->>'embedding_id' AS embedding_id,
                   meta->'completed' AS completed,calls AS attempts,input_tokens,
                   count(*) OVER () AS matched,sum(input_tokens) OVER () AS measured_input,
                   count(*) FILTER (WHERE input_tokens IS NULL) OVER () AS unmeasured
            """ + sql + " ORDER BY ts DESC,id DESC LIMIT 21", args).fetchall()
    keys = ("matched", "measured_input", "unmeasured")
    totals = {k: rows[0][k] for k in keys} if rows else None
    return {"from": start, "until": end, "totals": totals, "partial": len(rows)>20,
            "note": "実行記録の合計。再利用は含まない。取り込み集計との加算不可。記録のない実行の量は不明。",
            "events": [{k:v for k,v in r.items() if k not in keys} for r in rows[:20]]}


def _ingest(spec):
    run = spec.get("id")
    sql = "SELECT id,layer,status,created_at,published_at,extraction_snapshot FROM ingest_runs WHERE kb_id=%s"
    args = [_KB_ID]
    if run is not None:
        value = str(run)
        if not value.isascii() or not value.isdigit() or len(value)>18:
            return {"error": "取り込み ID を確認してください。"}
        sql += " AND id=%s"
        args.append(int(value))
    if spec.get("start") or spec.get("end"):
        try:
            args.extend(_period(spec))
        except (ValueError, TypeError):
            return {"error": "日付を確認してください。"}
        sql += " AND created_at >= %s AND created_at < %s"
    with _connect() as c:
        c.execute("SET LOCAL statement_timeout='5s'")
        rows = c.execute(sql + " ORDER BY id DESC LIMIT 21", args).fetchall()
    out = []
    for row in rows:
        record = {k:row.get(k) for k in ("id", "status", "layer", "created_at", "published_at")}
        counts = (row.get("extraction_snapshot") or {}).get("counts") or {}
        metrics = counts.get("embedding") or {}
        record["embedding"] = {k:metrics.get(k) for k in ("available", "new", "new_input_tokens", "api_calls", "incomplete_reason")}
        record["embedding"]["reused"] = (metrics.get("reused") or {}).get("total")
        out.append(record)
    return {"runs": out[:20], "partial": len(out)>20, "note": "開始日時順。reusedは再利用件数。トークン数に加算しない。"}


def _read(spec):
    source = spec.get("read")
    if source == "usage":
        return _usage(spec)
    if source == "resources":
        snap = ops_resources.snapshot()
        return {k: snap.get(k) for k in ("server", "app", "workers")}
    if source == "checks":
        return [_summary(x) for x in ops_checks.history()[:8]]
    if source == "embedding":
        return _embedding(spec)
    if source == "ingest":
        return _ingest(spec)
    if source == "audit":
        return [{k:r.get(k) for k in ("created_at", "action", "outcome", "severity")}
                for r in store.list_audit(limit=60)]
    if source == "answer":
        key = str(spec.get("id") or "").removeprefix("A-")
        if not key.isascii() or not key.isdigit() or len(key)>9:
            return {"error":"回答 ID を指定してください。"}
        with _connect() as c:
            row = c.execute(_SQL+" AND t.message_id=%s", (int(key),)).fetchone()
        return _detail(row) if row else {"error":"参照できる回答がありません。"}
    raise HTTPException(422, "未対応の参照要求です。")


def _save(actor, body, additions):
    with _connect() as c:
        if body.investigation is None:
            row = c.execute(
                "INSERT INTO ops_investigations(title,creator,editor,participants,turns,target) "
                "VALUES (%s,%s,%s,%s,%s,%s) RETURNING id,revision",
                (additions[0]["text"][:60], actor, actor, [actor], Json(jsonable_encoder(additions)), body.target)).fetchone()
        else:
            row = c.execute(
                "UPDATE ops_investigations SET editor=%s,updated_at=now(),revision=revision+1,turns=turns||%s::jsonb,"
                "participants=CASE WHEN %s=ANY(participants) THEN participants ELSE array_append(participants,%s) END "
                "WHERE id=%s AND revision=%s AND target=%s RETURNING id,revision",
                (actor, Json(jsonable_encoder(additions)),actor,actor,body.investigation,body.revision,body.target)).fetchone()
        if not row:
            raise HTTPException(409, "別の管理者が変更しました。最新の調査を開き直してください。")
        _audit_insert(c, actor, "admin.ops.append", "investigation", str(row["id"]),
                      detail={"check_run": additions[-1].get("run_id")})
    return row


@router.post("")
def send(body: Turn, request: Request):
    actor = _admin(request)
    question = kb_text._redact(body.question.strip())
    if not question:
        raise HTTPException(422, "質問を入力してください。")
    if not _one.acquire(blocking=False):
        raise HTTPException(409, "別の調査を実行中です。")
    try:
        started = time.monotonic()
        settings, target = _config()
        if target["target"] != body.target:
            raise HTTPException(409, "接続先が変わりました。再確認してください。")
        prev = _get(body.investigation) if body.investigation else None
        if prev and (prev["revision"] != body.revision or prev["target"] != body.target):
            raise HTTPException(409, "調査が更新されたか、送信先が変更されました。")
        history = prev["turns"] if prev else []
        allowed = history[-1].get("checks", []) if history else []
        selected = [i for i in ops_checks.investigation_checks(ops_checks.catalog()) if i["id"] in body.checks]
        if len(selected)!=len(body.checks) or not set(body.checks)<=set(allowed):
            raise HTTPException(422,"提案された項目を選び直してください。")
        if any(i["may_charge"] for i in selected) and not body.confirm_charge:
            raise HTTPException(422,"送信先と費用を確認してください。")
        store.audit(actor,"admin.ops.request","investigation",str(body.investigation or "new"),
                    detail={"checks":body.checks,"provider":target["kind"]})
        result = None
        if selected:
            result = _summary(ops_checks.run_checks(body.checks, body.confirm_charge, actor))
            result["recent"] = _read({"read":"audit"})[:10]
        try:
            references = []
            diagnostics = ops_diagnostics.Diagnostics(actor)

            def read(spec):
                data = diagnostics.read(spec) if spec["read"] in ops_diagnostics.SOURCES else _read(spec)
                references.append({"source": spec["read"], "at": datetime.now(_JST).isoformat(),
                                   "error": isinstance(data, dict) and "error" in data})
                if spec["read"] in ("tool_probe", "mcp_probe") and data.get("id"):
                    references[-1].update(tool=data["id"], status=data["status"], elapsed_ms=data.get("elapsed_ms"))
                return data

            route = None
            key, expected = ops_trace.requested(question, history)
            if key:
                ref = {"source": "route", "id": key, "at": datetime.now(UTC).isoformat()}
                route = ops_trace.observe(key, actor, ref, expected)
                references.append(ref)
            answer, checks = ops_assistant.investigate(
                settings, body.target, question, history, ops_checks.catalog(), read, result, route=route, started=started)
        except HTTPException:
            if result is None:
                raise
            answer = "動作確認の結果を記録しました。AI の応答を取得できませんでした。確認を繰り返さずに、この結果について質問できます。"
            checks = []
        now = datetime.now(UTC).isoformat()
        return _save(actor,body,[{"role":"user","text":question,"by":actor,"at":now},
            {"role":"assistant","text":answer,"checks":checks,"result":result,"references":references,
             "run_id":result["run_id"] if result else None,"at":now}])
    except HTTPException:
        raise
    except Exception as e:
        _log.warning("運用調査を完了できません (%s)",type(e).__name__)
        raise HTTPException(503,"調査を完了できませんでした。動作確認の記録を確認してください。") from e
    finally:
        _one.release()
