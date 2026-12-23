"""es_search の再ランキング（比較用）。既定では動かず、候補をサーバー側で確かめ直してから送り、失敗は元の順位と理由で返す。
差し替えは外部境界（ES の `_req`・埋め込み・Infinity への HTTP・設定の保存先・資料の実在）だけ。
"""
from __future__ import annotations

import copy
import io
import json
import time
import urllib.error
from types import SimpleNamespace

import pytest

from sherpa import (documents, embeddings, llm, mcp_context, mcp_server, path_rules, scope_sel, store, tool_call_log,
                    tool_dispatch)
from sherpa.es import base, indices, search
from sherpa.mcp_http import keys

ADDR, MODEL = "http://gpu.internal:7997", "demo/rank"
QUERY = "架空の在庫の数え方"
FULL = {"a.md": "架空の会議室の予約手順の全文", "b.md": "架空の棚卸しの全文 password: sample-value", "c.md": "架空の在庫を数える手順の全文"}
EC = {"provider": "ollama", "url": "http://127.0.0.1:11434", "model": "m", "dim": 3}
META = {"embed_provider": "ollama", "embed_model": "m", "dim": 3, "quant": embeddings.ES_VECTOR_QUANT,
        "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID}


def _row(doc, chunk=None, line=1):
    source = {"doc_id": doc, "line": line, "text": FULL.get(doc, "架空の全文"), "ext": ".md"}
    return {"_id": f"{doc}#{chunk or line}", "_score": 1.0, "_source": {**source, **({"chunk_id": chunk} if chunk else {})}}


class Es:
    """検索には a・b・c の順（本文は短い抜粋）、候補の取り直しには `current` を返す。"""

    def __init__(self):
        self.rows = [_row("a.md", "c1"), _row("b.md", "c2"), _row("c.md", line=7)]
        self.current = None
        self.refetches = []

    def req(self, method, path, body=None, **kw):
        if "vector_text" in (body.get("_source") or []):
            self.refetches.append(body)
            if isinstance(self.current, Exception):
                raise self.current
            return {"hits": {"hits": self.rows if self.current is None else self.current}}
        return {"hits": {"hits": [{**r, "highlight": {"text": ["架空の<em>抜粋</em>"]}} if "highlight" in body else r
                                  for r in self.rows]}}


class Infinity:
    """後ろの候補ほど高い点数を返す。`answer` に置いた応答・例外を優先する。"""

    def __init__(self):
        self.sent = []
        self.answer = None

    def open(self, request, timeout=None):
        body = json.loads(request.data)
        self.sent.append(SimpleNamespace(url=request.full_url, body=body, timeout=timeout))
        if isinstance(self.answer, Exception):
            raise self.answer
        rows = [{"index": i, "relevance_score": float(i)} for i in range(len(body["documents"]))]
        return io.BytesIO(json.dumps(self.answer or {"model": body["model"], "results": rows}).encode())


@pytest.fixture
def env(monkeypatch):
    es, infinity = Es(), Infinity()
    settings = {"ollama_allowlist": ["gpu.internal:7997"],
                "ai_assignments": {"rerank": {"connection": ADDR, "model": MODEL}},
                "ai_registry": {ADDR: {"name": "検索用", "kind": "infinity", "models": [{"name": MODEL, "rerank": True}]}}}
    for name in ("get_system_settings", "_read_system_settings_fresh"):
        monkeypatch.setattr(store, name, lambda **kw: copy.deepcopy(settings))
    monkeypatch.setattr(base, "available", lambda: True)
    monkeypatch.setattr(base, "_req", es.req)
    monkeypatch.setattr(base, "_embed_system_settings_snapshot", lambda: {})
    monkeypatch.setattr(indices, "_alias_targets", lambda w: ["physical"])
    monkeypatch.setattr(indices, "_index_meta_read", lambda *a, **kw: (dict(META), False))
    monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: dict(EC))
    monkeypatch.setattr(embeddings, "vector_to_es_bytes", lambda v: [1, 2, 3])
    monkeypatch.setattr(search, "_embed_query", lambda q, ec, world: ([[0.1, 0.2, 0.3]], 1))
    monkeypatch.setattr(documents, "existing_rels", lambda world, rels, **kw: set(rels))
    monkeypatch.setattr(llm, "urlopen_no_redirect", infinity.open)
    monkeypatch.delenv(store.CHILD_SNAPSHOT_ENV, raising=False)
    return SimpleNamespace(es=es, infinity=infinity, settings=settings)


def _run(args=None, *, scope=scope_sel.ALL, context=None, **kw):
    with mcp_context.use(mcp_context.McpContext({"SHERPA_MCP_WORLD": "w", **(context or {})})):
        view = tool_dispatch.run_tool("es_search", {"query": QUERY, **(args or {})}, "w", scope, **kw)[0]
        return view, tool_dispatch.pop_hit_ranks()


def _docs(view):
    return [h["doc_id"] for h in view["hits"]]


def test_default_keeps_rrf_order_and_sends_nothing(env):
    for args in ({}, {"mode": "hybrid"}, {"rerank": False}):
        view, ranks = _run(args)
        assert _docs(view) == ["a.md", "b.md", "c.md"] and ranks == [1, 2, 3]
        assert "rerank" not in view and view["mode_used"] == "hybrid"
    assert not env.infinity.sent and not env.es.refetches


def test_requested_rerank_sends_refetched_full_texts_and_reorders(env):
    view, ranks = _run({"rerank": True})
    assert _docs(view) == ["c.md", "b.md", "a.md"] and ranks == [3, 2, 1]
    assert view["rerank"].pop("elapsed_ms") >= 0
    assert view["rerank"] == {"status": "applied", "candidates": 3}
    [sent] = env.infinity.sent
    assert sent.url == ADDR + "/rerank" and sent.body["model"] == MODEL and sent.body["query"] == QUERY
    assert sent.body["documents"] == [FULL["a.md"], "架空の棚卸しの全文 password: [REDACTED]", FULL["c.md"]]


@pytest.mark.parametrize("args, reason", [
    ({}, None), ({"mode": "keyword"}, "not_hybrid"), ({"mode": "vector"}, "not_hybrid"),
    ({"exact": "AB-01"}, "exact"), ({"query": "", "exact": "AB-01"}, "exact")])
def test_always_applies_only_to_hybrid(env, args, reason):
    view, _ = _run(args, context={"SHERPA_MCP_RERANK": "always"})
    if reason is None:
        assert view["rerank"]["status"] == "applied" and len(env.infinity.sent) == 1
    else:
        assert view["rerank"] == {"status": "skipped", "reason": reason} and not env.infinity.sent
        assert _docs(view) == ["a.md", "b.md", "c.md"]


def test_explicit_false_wins_over_the_always_switch(env):
    view, ranks = _run({"rerank": False}, context={"SHERPA_MCP_RERANK": "always"})
    assert _docs(view) == ["a.md", "b.md", "c.md"] and ranks == [1, 2, 3]
    assert "rerank" not in view and not env.infinity.sent and not env.es.refetches


def test_admin_check_is_not_reranked_by_the_always_switch(env):
    view, _ = _run(context={"SHERPA_MCP_RERANK": "always", mcp_context.CHECK_PAID_ENV: "0"})
    assert "rerank" not in view and not env.infinity.sent


def test_keyword_fallback_is_not_reranked(env, monkeypatch):
    monkeypatch.setattr(search, "_embed_query", lambda *a: None)
    view, _ = _run({"rerank": True})
    assert view["degrade_reason"] == "query_embed_failed" and view["rerank"] == {"status": "skipped", "reason": "not_hybrid"}
    assert not env.infinity.sent


def _unassign(s): s["ai_assignments"] = {}
def _unregister(s): s["ai_registry"] = {}
def _drop_use(s): s["ai_registry"][ADDR]["models"][0]["rerank"] = False
def _other_kind(s): s["ai_registry"][ADDR]["kind"] = "ollama"
def _disallow(s): s["ollama_allowlist"] = []
def _plain_http_key(s): s["infinity_keys"] = {ADDR: {"key": "sample-infinity-key", "mark": "m"}}


@pytest.mark.parametrize("change, reason", [
    (_unassign, "not_assigned"), (_unregister, "not_registered"), (_drop_use, "not_registered"),
    (_other_kind, "not_allowed"), (_disallow, "not_allowed"), (_plain_http_key, "not_allowed")])
def test_settings_are_rechecked_before_sending(env, caplog, change, reason):
    change(env.settings)
    view, _ = _run({"rerank": True})
    assert (view["rerank"]["status"], view["rerank"]["reason"]) == ("failed", reason)
    assert _docs(view) == ["a.md", "b.md", "c.md"] and not env.infinity.sent
    assert "sample-infinity-key" not in caplog.text + json.dumps(view)


def test_unreadable_or_copied_settings_are_not_trusted(env, monkeypatch):
    monkeypatch.setenv(store.CHILD_SNAPSHOT_ENV, json.dumps({"system": env.settings, "user": {}}))
    assert _run({"rerank": True})[0]["rerank"]["reason"] == "settings_unavailable"
    monkeypatch.delenv(store.CHILD_SNAPSHOT_ENV)

    def down(**kw):
        raise OSError("down")

    monkeypatch.setattr(store, "_read_system_settings_fresh", down)
    assert _run({"rerank": True})[0]["rerank"]["reason"] == "settings_unavailable"
    assert not env.infinity.sent


@pytest.mark.parametrize("answer, reason", [
    (urllib.error.URLError(TimeoutError()), "rerank_timeout"),
    (urllib.error.URLError(ConnectionRefusedError("private")), "rerank_transport"),
    (urllib.error.HTTPError(ADDR, 503, "private", {}, None), "rerank_http"),
    ({"model": "demo/other", "results": []}, "rerank_model"),
    ({"model": MODEL, "results": [{"index": 0, "relevance_score": 1.0}]}, "rerank_count")])
def test_failure_returns_the_original_order_and_recovers(env, caplog, answer, reason):
    caplog.set_level("DEBUG")
    before = _run()[0]
    env.infinity.answer = answer
    view, ranks = _run({"rerank": True})
    mark = view.pop("rerank")
    assert (mark["status"], mark["reason"], mark["candidates"]) == ("failed", reason, 3)
    assert view == before and ranks == [1, 2, 3]
    assert not [w for w in (QUERY, "gpu.internal", "private", *FULL.values()) if w in caplog.text]
    env.infinity.answer = None
    assert _docs(_run({"rerank": True})[0]) == ["c.md", "b.md", "a.md"]


@pytest.mark.parametrize("current, reason", [
    ([_row("a.md", "c1"), _row("b.md", "c2")], "candidates_changed"),
    ([_row("a.md", "c1"), _row("b.md", "other"), _row("c.md", line=7)], "candidates_changed"),
    (OSError("down"), "candidates_unavailable")])
def test_candidates_that_cannot_be_refetched_are_not_sent(env, current, reason):
    env.es.current = current
    view, _ = _run({"rerank": True})
    assert view["rerank"]["reason"] == reason and _docs(view) == ["a.md", "b.md", "c.md"]
    assert not env.infinity.sent


def test_out_of_scope_and_excluded_candidates_are_not_sent(env, monkeypatch):
    assert _run({"rerank": True}, scope=["別の期"])[0]["rerank"]["reason"] == "candidates_changed"
    assert {"terms": {"scopes": ["別の期"]}} in env.es.refetches[-1]["query"]["bool"]["filter"]
    rules = path_rules.Rules([path_rules.Rule("b.md", path_rules.KIND_EXCLUDE)])
    monkeypatch.setattr(path_rules, "rules_for", lambda world: rules)
    assert _run({"rerank": True})[0]["rerank"]["reason"] == "candidates_changed"
    assert not env.infinity.sent


def test_sensitive_document_is_never_a_candidate(env):
    env.es.rows.append(_row("server.pem", "c9"))
    view, _ = _run({"rerank": True})
    assert view["rerank"]["status"] == "applied" and view["excluded_hits"] == {"withheld": 1}
    assert len(env.infinity.sent[0].body["documents"]) == 3
    assert "server.pem" not in json.dumps(env.es.refetches[0])


def test_admin_priority_stays_first(env, monkeypatch):
    rules = path_rules.Rules([path_rules.Rule("a.md", path_rules.KIND_PRIORITY)])
    monkeypatch.setattr(path_rules, "rules_for", lambda world: rules)
    assert _docs(_run({"rerank": True})[0]) == ["a.md", "c.md", "b.md"]


def test_wait_fits_in_the_tool_deadline(env):
    view, _ = _run({"rerank": True}, deadline=time.monotonic() + 3)
    assert view["rerank"]["reason"] == "deadline" and not env.infinity.sent
    _run({"rerank": True}, deadline=time.monotonic() + 15)
    assert 0 < env.infinity.sent[0].timeout <= 10


def test_settings_reread_time_is_taken_from_the_wait(env, monkeypatch):
    real, state, limits = time.monotonic, {"elapsed": 0.0, "read_sec": 4.0}, []

    def slow_read(**kw):
        limits.append(kw)
        state["elapsed"] += state["read_sec"]
        return copy.deepcopy(env.settings)

    monkeypatch.setattr(time, "monotonic", lambda: real() + state["elapsed"])
    monkeypatch.setattr(store, "_read_system_settings_fresh", slow_read)
    view, _ = _run({"rerank": True}, deadline=time.monotonic() + 15)
    assert view["rerank"]["status"] == "applied" and 0 < env.infinity.sent[0].timeout <= 6
    assert 0 < limits[-1]["connect_timeout"] <= 10 and 0 < limits[-1]["statement_timeout_ms"] <= 10_000

    env.infinity.sent.clear()
    state["read_sec"] = 11.0
    view, ranks = _run({"rerank": True}, deadline=time.monotonic() + 15)
    assert (view["rerank"]["status"], view["rerank"]["reason"]) == ("failed", "deadline")
    assert _docs(view) == ["a.md", "b.md", "c.md"] and ranks == [1, 2, 3] and not env.infinity.sent

    state["read_sec"] = 0.0
    assert _docs(_run({"rerank": True}, deadline=time.monotonic() + 15)[0]) == ["c.md", "b.md", "a.md"]


def test_answer_after_the_deadline_is_not_used(env, monkeypatch):
    real, state = time.monotonic, {"elapsed": 0.0, "answer_sec": 11.0}

    def slow_open(request, timeout=None):
        state["elapsed"] += state["answer_sec"]
        return env.infinity.open(request, timeout)

    monkeypatch.setattr(time, "monotonic", lambda: real() + state["elapsed"])
    monkeypatch.setattr(llm, "urlopen_no_redirect", slow_open)
    view, ranks = _run({"rerank": True}, deadline=time.monotonic() + 15)
    assert (view["rerank"]["status"], view["rerank"]["reason"]) == ("failed", "deadline")
    assert _docs(view) == ["a.md", "b.md", "c.md"] and ranks == [1, 2, 3] and len(env.infinity.sent) == 1

    state["answer_sec"] = 0.0
    assert _docs(_run({"rerank": True}, deadline=time.monotonic() + 15)[0]) == ["c.md", "b.md", "a.md"]


def test_tail_beyond_the_candidate_cap_keeps_its_order(env, monkeypatch):
    from sherpa.parts.read.kb_tools import rerank_hits
    monkeypatch.setattr(rerank_hits, "CANDIDATES_MAX", 2)
    view, _ = _run({"rerank": True})
    assert _docs(view) == ["b.md", "a.md", "c.md"] and view["rerank"]["candidates"] == 2


def test_rerank_must_be_boolean(env):
    for value in ("true", 1):
        assert _run({"rerank": value})[0]["error"].startswith("rerank は")
    assert not env.infinity.sent


# ---- MCP の一覧・呼び出し・記録 ----

def _mcp(method, params=None, context=None):
    with mcp_context.use(mcp_context.McpContext({"SHERPA_MCP_WORLD": "w", "SHERPA_MCP_SCOPE_ALL": "1", **(context or {})})):
        return mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})["result"]


def _listed(env):
    return next(t for t in _mcp("tools/list")["tools"] if t["name"] == "es_search")["inputSchema"]["properties"]


def test_option_is_listed_only_while_a_model_is_assigned(env):
    assert _listed(env)["rerank"]["type"] == "boolean"
    _unassign(env.settings)
    assert "rerank" not in _listed(env) and "exact" in _listed(env)


def test_option_works_through_the_mcp_call_and_is_recorded(env):
    call = {"name": "es_search", "arguments": {"query": QUERY, "rerank": True}}
    view = json.loads(_mcp("tools/call", call)["content"][0]["text"])
    assert _docs(view) == ["c.md", "b.md", "a.md"] and view["rerank"]["status"] == "applied"
    row = tool_call_log.summarize_result("es_search", call["arguments"], view, False, {})
    assert row["rerank"] == view["rerank"] == tool_call_log.route_marks(row)["rerank"]


def test_other_search_tools_do_not_accept_the_option(env):
    out = _mcp("tools/call", {"name": "ripgrep_search", "arguments": {"query": "x", "rerank": True}})
    assert out["isError"] and json.loads(out["content"][0]["text"])["arguments"] == ["rerank"]


def test_window_passes_the_always_switch_to_the_tool_context(monkeypatch):
    row = {"context": {path_rules.ENV_KEY: ""}, "world": "w"}
    monkeypatch.delenv("SHERPA_MCP_RERANK", raising=False)
    assert keys.build_context(row).get("SHERPA_MCP_RERANK") == ""
    monkeypatch.setenv("SHERPA_MCP_RERANK", "always")
    assert keys.build_context(row).get("SHERPA_MCP_RERANK") == "always"
