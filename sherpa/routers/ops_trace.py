"""運用調査に使う回答ごとの経路。資料名は管理画面を開くたびに照合する。"""
from __future__ import annotations

import hashlib
import json
import re

from sherpa import doc_reach, path_rules, tool_call_log, trace_route, worlds
from sherpa.ingest.text_kind import is_sensitive_doc_id
from sherpa.store.db import _connect

from .admin_answers import _FROM

_ROUTE = """
SELECT t.world, t.call_log_missing, t.search_truncated, t.opened_unknown,
       m.answer->'citations' AS citations, m.answer->'sources' AS sources,
       m.answer->'sources_unverified' AS sources_unverified,
       jsonb_build_object('citations',m.answer->'data'->'citations') AS data,
       m.answer->'referenced_docs' AS referenced_docs, m.answer->'referenced_docs_more' AS referenced_docs_more,
       m.answer->'referenced_docs_hidden' AS referenced_docs_hidden,
       m.answer->'found_docs' AS found_docs, m.answer->'found_docs_more' AS found_docs_more,
       m.answer->'found_docs_hidden' AS found_docs_hidden,
       (SELECT jsonb_build_object('calls',i.detail->'calls','truncated',i.truncated,
                                  'items',i.items,'plan',i.detail->'plan','plan_truncated',i.detail->'plan_truncated')
         FROM investigation_records i
         WHERE i.message_id=t.message_id AND i.conversation_id=t.conversation_id) AS record
""" + _FROM + " AND t.message_id=%s AND c.version=t.world"
_ANSWER = re.compile(r"(?<![a-zA-Z0-9_-])A-([1-9][0-9]{0,8})(?![a-zA-Z0-9_-])")
_UNAVAILABLE = {"error": "参照できる回答がありません。"}


def _latest(turns):
    return next((ref for turn in reversed(turns) for ref in turn.get("references", [])
                 if ref.get("source") == "route" and not ref.get("error")), None)


def requested(question, history):
    ids = set(_ANSWER.findall(question.split("\n引用\n", 1)[0]))
    if ids:
        return (int(ids.pop()), None) if len(ids) == 1 else (None, None)
    if re.search(r"(?<![A-Za-z0-9])D[1-9][0-9]*(?![A-Za-z0-9])", question):
        ref = _latest(history)
        if ref:
            return ref["id"], ref["digest"]
    return None, None


def _rows(values):
    return [r for r in values if isinstance(r, dict)] if isinstance(values, list) else []


def _ledger_paths(record):
    if isinstance(record.get("plan"), str):
        from sherpa.providers.codex import plan_ledger

        return set(plan_ledger._plan_refs(plan_ledger.parse_plan(record["plan"])))
    items = record.get("items")
    if not isinstance(items, dict):
        return set()
    return {e["path"] for item in items.values() if isinstance(item, dict)
            for e in _rows(item.get("evidence")) if isinstance(e.get("path"), str)}


def _annotate(view, paths, record, row):
    """既存の資料番号に一致する記録だけを表示に足す。台帳の記述を読み取りの証明には使わない。"""
    ledger = _ledger_paths(record)
    cit = row.get("citations")
    cit = cit if isinstance(cit, dict) else {}
    docs = {r["doc"]: r for r in _rows(cit.get("docs")) if isinstance(r.get("doc"), str)}
    results = {r["doc"]: r for r in _rows(cit.get("read_results")) if isinstance(r.get("doc"), str)}
    failed = {d["doc"] for step in view["route"] if step["status"] == "error"
              and step["tool"] in tool_call_log.OPEN_TOOLS for d in step["docs"]}
    view["unmatched_ledger"] = bool(ledger.difference(paths.values()))
    view["ledger_available"] = isinstance(record.get("plan"), str) or bool(record.get("items"))
    if (record.get("plan_truncated") or cit.get("docs_more") or cit.get("marks_more")
            or cit.get("record_complete") is False or view["unmatched_ledger"]):
        view["partial"] = True
    for doc in view["documents"]:
        path = paths[doc["doc"]]
        source, result = docs.get(path, {}), results.get(path, {})
        doc["ledger"] = path in ledger
        doc["failed"] = doc["doc"] in failed or result.get("failed") is True
        doc["image"] = result.get("image") is True
        doc["snippet"] = source.get("content_kind") == "snippet"
        if source.get("content_kind") == "read":
            doc["opened"] = True
            for pair in source.get("read") if isinstance(source.get("read"), list) else []:
                if (isinstance(pair, list) and len(pair) == 2 and all(type(n) is int for n in pair)
                        and 0 < pair[0] <= pair[1] <= 999999999 and pair not in doc["ranges"]):
                    doc["ranges"].append(pair)
        locations = source.get("loc")
        pages = [int(loc[2:]) for loc in (locations if isinstance(locations, list) else [])
                 if isinstance(loc, str) and re.fullmatch(r"p\.[1-9][0-9]{0,8}", loc)]
        doc["pages"] = pages[:4]
        if len(doc["ranges"]) > 4 or len(pages) > 4 or source.get("read_more"):
            view["partial"] = True
            del doc["ranges"][4:]


def _load(key, actor, *, display=False):
    with _connect() as c:
        row = c.execute(_ROUTE, (key,)).fetchone()
    if not row:
        return None
    allowed = worlds.accessible_world_ids(actor)
    if allowed is not None and row["world"] not in allowed:
        return None
    record = row.pop("record") or {}
    calls = record.get("calls")
    view, paths = trace_route.project(calls, row)
    if record.get("truncated") or row["search_truncated"] or row["call_log_missing"]:
        view["partial"] = True
    if row["call_log_missing"] or row["opened_unknown"]:
        view["opened_unknown"] = True
        for doc in view["documents"]:
            if doc["opened"] is False:
                doc["opened"] = None
    digest = hashlib.sha256(json.dumps([row["world"], view, paths], sort_keys=True).encode()).hexdigest()
    if display:
        _annotate(view, paths, record, row)
    return row["world"], view, paths, digest


def observe(key, actor, ref, expected):
    loaded = _load(key, actor)
    if not loaded or (expected is not None and expected != loaded[3]):
        ref["error"] = True
        return _UNAVAILABLE
    _, view, _, ref["digest"] = loaded
    return {"answer_id": key, **view}


def answer_view(key, actor, expected=None):
    try:
        loaded = _load(key, actor, display=True)
        if not loaded or (expected is not None and loaded[3] != expected):
            return _UNAVAILABLE
        return _with_names(loaded)
    except (OSError, path_rules.PathRulesUnavailable, TypeError, ValueError, AttributeError):
        return _UNAVAILABLE


def _with_names(loaded):
    world, view, paths, _ = loaded
    rules = path_rules.rules_for(world)
    for doc in view["documents"]:
        path = paths.get(doc["doc"])
        if (path and not is_sensitive_doc_id(path) and not path_rules.hidden_doc(rules, path)
                and doc_reach.doc_reachable(path, world)):
            doc["path"] = path
    return view


def decorate(turns, actor):
    """直近の参照だけに表示用の対応表を付け、履歴には保存しない。"""
    ref = _latest(turns)
    if ref:
        ref["view"] = answer_view(ref["id"], actor, ref.get("digest") or "")
