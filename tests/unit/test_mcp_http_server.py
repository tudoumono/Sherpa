"""道具のサーバーの HTTP の窓口: 本物の HTTP（127.0.0.1）で鍵・ホスト名・文脈ごとの状態・範囲を確かめる。DB 到達不能なら skip。"""
from __future__ import annotations

import asyncio
import atexit
import contextlib
import json
import logging
import os
import socket
import threading
import time

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")

import httpx
import psycopg
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
import httpx2

from sherpa import mcp_context, mcp_server as M, proxy_bypass, store, tool_call_log
from sherpa.mcp_http import server as S
from sherpa.store import mcp_keys

pytestmark = pytest.mark.usefixtures("real_mcp_window")  # 本物の窓口・鍵の台帳を確かめる（共通の偽物を当てない）

_ASK = {"prompt": "対象範囲は？", "mode": "single", "options": [{"label": "A"}, {"label": "B"}]}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def window():
    try:
        with store._connect(connect_timeout=5) as c:
            c.execute("SELECT 1")
    except psycopg.OperationalError as e:
        pytest.skip(f"DB down: {e}")
    store.init_schema()
    port = _free_port()
    app = S.create_app(port)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    assert srv.started
    yield port, app
    srv.should_exit = True
    t.join(timeout=15)


def _issue(ctx=None, ttl=300, world="v1"):
    ctx = ctx or {}
    if "SHERPA_MCP_SCOPE" not in ctx:   # 範囲の指定が無い鍵は未選択（共有資料を見ない）。道具の動きを見る試験は全体を明示する
        ctx = {"SHERPA_MCP_SCOPE_ALL": "1", **ctx}
    return mcp_keys.issue_key(ctx, user_id="u1", world=world, ttl_sec=ttl)


def _run(port, key, fn):
    async def go():
        client = httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}, trust_env=False)
        async with streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=client) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                return await fn(session)
    return asyncio.run(go())


def _text(res) -> str:
    return res.content[0].text


def _post(port, key=None, host=None):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if host:
        headers["Host"] = host
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
    with httpx.Client(trust_env=False, timeout=10) as client:
        return client.post(f"http://127.0.0.1:{port}/mcp", json=body, headers=headers)


def test_no_key_is_401_and_unknown_host_is_421(window):
    port, _ = window
    assert _post(port).status_code == 401
    key = _issue()
    assert _post(port, key).status_code == 200
    assert _post(port, key, host="evil.example:%d" % port).status_code == 421


def test_expired_and_revoked_keys_are_refused(window):
    port, _ = window
    assert _post(port, _issue(ttl=-5)).status_code == 401
    key = _issue()
    assert _post(port, key).status_code == 200
    assert mcp_keys.revoke_key(key) is True
    assert _post(port, key).status_code == 401


def test_tools_list_matches_stdio_handle_for_the_same_context(window):
    port, _ = window
    for extra in ({}, {"SHERPA_MCP_TOOLSET": "plain"}, {"SHERPA_MCP_LAYER": "code", "SHERPA_MCP_ASK_DISABLED": "1"}):
        key = _issue(extra)
        got = _run(port, key, lambda s: s.list_tools())
        want = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        mcp_context.McpContext({"SHERPA_MCP_WORLD": "v1", "SHERPA_MCP_SCOPE_ALL": "1", **extra}))["result"]["tools"]
        assert [t.name for t in got.tools] == [t["name"] for t in want]
        assert [t.input_schema for t in got.tools] == [t["inputSchema"] for t in want]


def test_key_scope_cannot_be_widened_by_tool_arguments(window):
    port, _ = window
    all_key, scoped = _issue(), _issue({"SHERPA_MCP_SCOPE": "4期/00_共通"})

    async def hits(s):
        out = []
        for args in ({"query": "TAX-RATE"}, {"query": "TAX-RATE", "path_prefix": "4期/03_開発"},
                     {"query": "TAX-RATE", "scope": ["4期"], "world": "other"}):
            out.append(json.loads(_text(await s.call_tool("ripgrep_search", args))))
        return out

    def path(h):
        return h.get("rel_path") or h["doc_id"]

    wide = _run(port, all_key, hits)
    assert any(not path(h).startswith("4期/00_共通") for h in wide[0]["hits"])
    for body in _run(port, scoped, hits):
        assert all(path(h).startswith("4期/00_共通") for h in body.get("hits", []))


def test_state_is_per_key_and_per_session_and_dropped_on_revoke(window):
    port, app = window
    a, b = _issue(), _issue()

    async def ask_twice(s):
        return [_text(await s.call_tool("ask_user", _ASK)) for _ in range(2)]

    async def ask_once(s):
        return _text(await s.call_tool("ask_user", _ASK))

    a1 = _run(port, a, ask_twice)
    assert M._ASK_RESULT_FIRST in a1[0] and M._ASK_RESULT_AGAIN in a1[1]
    assert M._ASK_RESULT_FIRST in _run(port, b, ask_once)    # 別の鍵
    assert M._ASK_RESULT_FIRST in _run(port, a, ask_once)    # 同じ鍵でも別のセッション
    reg = app.state.registry
    a_id = mcp_keys.lookup_key(a)["id"]

    def held(key_id):
        return sum(1 for e in reg._entries.values() if e.key_id == key_id)

    assert held(a_id) == 2 and held(mcp_keys.lookup_key(b)["id"]) == 1
    mcp_keys.revoke_key(a)
    reg.sweep()
    assert held(a_id) == 0 and held(mcp_keys.lookup_key(b)["id"]) == 1


def test_secret_settings_are_refused_in_the_context():
    for bad in ({"SHERPA_MCP_SETTINGS": "{}"}, {"NEO4J_PASSWORD": "x"}, {"SHERPA_MCP_API_TOKEN": "x"},
                {"SHERPA_MCP_SCOPE": 1}, {"SHERPA_MCP_X": "http://u:p@h/"}):
        with pytest.raises(ValueError):
            mcp_keys.validate_context(bad)


def test_db_holds_only_the_hash_of_the_key(window):
    key = _issue({"SHERPA_MCP_SCOPE": "a"})
    with store._connect() as c:
        row = c.execute("SELECT * FROM mcp_keys WHERE key_hash = %s", (mcp_keys.hash_key(key),)).fetchone()
    assert row is not None and key not in json.dumps(row, default=str)
    assert row["world"] == "v1" and row["context"]["SHERPA_MCP_WORLD"] == "v1" and row["revoked_at"] is None


def test_proxy_environment_does_not_break_local_clients(window, monkeypatch):
    port, _ = window
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1,[::1]")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    proxy_bypass.apply()
    assert _post(port).status_code == 401
    assert _post(port, _issue()).status_code == 200


def test_call_logs_of_two_sessions_of_one_key_keep_separate_procs(window, tmp_path):
    port, _ = window
    key = _issue({"SHERPA_MCP_CALL_LOG_DIR": str(tmp_path), "SHERPA_MCP_TURN_ID": "t1"})

    async def call(s):
        await s.call_tool("ripgrep_search", {"query": "TAX-RATE"})

    _run(port, key, call)
    _run(port, key, call)
    merged = tool_call_log.merge_call_logs(tmp_path, "t1")
    assert len(merged.rows) == 2 and merged.duplicate_rows == 0
    assert len({r["proc"] for r in merged.rows}) == 2 and len({r["call_id"] for r in merged.rows}) == 2


@pytest.fixture
def window_without_pool(window):
    """道具を同じプロセスで動かす窓口（試験が道具の結果を差し替えられる）。DB の確かめは `window` に任せる。"""
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(S.create_app(port, pool_size=0), host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    assert srv.started
    yield port
    srv.should_exit = True
    t.join(timeout=15)


def test_child_reads_question_and_fault_reach_the_turn_state_through_the_call_log(window_without_pool, tmp_path,
                                                                                 monkeypatch):
    """親役と子役の 2 つのセッションを本物の窓口へつなぐ。子の読み・子の ask_user の質問・子の障害が、まとめた記録の事実から取れて、
    ターンの状態（出典の候補・確認カード・縮退の印）に入る。"""
    from types import SimpleNamespace
    from sherpa import tool_dispatch
    from sherpa.providers.codex import turn_candidates, turn_finish

    def run_tool(name, args, world, scope, **kw):
        if name == "graph_neighbors":
            return {"error": "graph_unavailable"}, set(), [], []
        return {"text": "本文", "start_line": 1, "end_line": 1}, set(), [], []

    monkeypatch.setattr(tool_dispatch, "run_tool", run_tool)
    port = window_without_pool
    key = _issue({"SHERPA_MCP_CALL_LOG_DIR": str(tmp_path), "SHERPA_MCP_TURN_ID": "t-child"})

    async def parent(s):
        await s.call_tool("read_doc", {"doc_id": "親/a.md"})

    async def child(s):
        await s.call_tool("read_doc", {"doc_id": "子/b.md"})
        await s.call_tool("ask_user", _ASK)
        await s.call_tool("graph_neighbors", {"name": "請求"})

    _run(port, key, parent)
    _run(port, key, child)
    st = SimpleNamespace(_call_log_dir=tmp_path, turn_uid="t-child", codex_home=tmp_path, _shape_attempts=set(), _mcp_error_codes=[],
                         _mcp_read_docs=[], _mcp_listed_docs=[], codex_question=None, _ledger_review_reverted=False,
                         _personal=SimpleNamespace(files=[], read_rels=[]), _mcp_tool_result_clipped=0,
                         _mcp_search_truncated=0, _mcp_coverage_write_failed=0, _wall_clock_state={"hit": False},
                         _limits_merged=False)
    turn_candidates._absorb_call_facts(st)
    assert st._mcp_read_docs == ["親/a.md", "子/b.md"]
    assert st.codex_question["prompt"] == "対象範囲は？" and st._mcp_error_codes == ["graph_unavailable"]
    st.__dict__.update(_auto_continue_count=0, _plain=False, _graph_schema_era_error=None,
                       _mcp_total_budget_hit=False, _mcp_tool_calls_exhausted=False, call_log=None)
    env: dict = {}
    turn_finish._merge_limits(st, env, st._mcp_error_codes)
    assert env["graph_degraded"] == "graph_unavailable"


def test_pages_opened_as_images_by_parent_and_child_sessions_of_one_key_add_up(window_without_pool, monkeypatch):
    """親役と子役の 2 つのセッション（同じ鍵）から開いたページの画像が、1 つの回答の数として合算され、5 枚目に区切りの知らせが付く。"""
    from sherpa import tool_dispatch

    def run_tool(name, args, world, scope, **kw):
        page = int(args["page"])
        return {"doc_id": args["doc_id"], "page": page, "total_pages": 9,
                "path": f"/derived/{args['doc_id']}.pages/p{page:04d}.0123456789abcdef.d150.full.v1.png"}, set(), [], []

    monkeypatch.setattr(tool_dispatch, "run_tool", run_tool)
    port = window_without_pool
    key = _issue()

    def opener(pages):
        async def go(s):
            return [json.loads(_text(await s.call_tool("pdf_page_image", {"doc_id": "a.pdf", "page": p}))) for p in pages]
        return go

    parent = _run(port, key, opener([1, 2]))
    child = _run(port, key, opener([3, 2, 4]))
    last = _run(port, key, opener([5]))[0]
    assert [o["viewed"]["in_answer"] for o in parent + child] == [1, 2, 3, 3, 4]
    assert child[1]["already_viewed"] is True
    assert last["section_reached"] is True and last["viewed"]["this_doc"] == "1-5" and last["not_viewed"] == "6-9"
    other = _run(port, _issue(), opener([1]))[0]
    assert other["viewed"]["in_answer"] == 1 and "already_viewed" not in other


@pytest.mark.parametrize("saved, told_at", [({"pdf_image_section_pages": 2}, 2), ({}, 5), ({"pdf_image_section_pages": 51}, 5)])
def test_the_section_size_in_the_settings_reaches_the_window_through_the_turn_context(window_without_pool, monkeypatch,
                                                                                      tmp_path, saved, told_at):
    """全体設定の区切りの数が、回答の側の道具のサーバーへの env → 鍵の文脈 → 窓口の結果まで届く。未設定・範囲の外は既定の 5。"""
    from types import SimpleNamespace
    from sherpa import tool_dispatch
    from sherpa.providers.codex import codex_cli

    monkeypatch.setattr(tool_dispatch, "run_tool", lambda name, args, *a, **kw: ({
        "doc_id": args["doc_id"], "page": int(args["page"]), "total_pages": 9,
        "path": f"/derived/a.pdf.pages/p{int(args['page']):04d}.0123456789abcdef.d150.full.v1.png"}, set(), [], []))
    owner = SimpleNamespace(_system_settings=saved, _ollama_base_url=None)
    st = SimpleNamespace(_plain=False, _tmp=str(tmp_path), _ledger_style="json", _investigation_dir_real=str(tmp_path),
                         _ledger_required_extra=(), turn_uid="t-section", _plan_review_cap=None)
    env = codex_cli._launch_mcp_env(owner, SimpleNamespace(scope_meta={}, conversation_id=None), st)
    key = _issue(mcp_keys.context_from_env(env))

    async def go(s):
        return [json.loads(_text(await s.call_tool("pdf_page_image", {"doc_id": "a.pdf", "page": p}))) for p in range(1, 6)]

    out = _run(window_without_pool, key, go)
    assert [n + 1 for n, o in enumerate(out) if o.get("section_reached")] == [n for n in range(1, 6) if n % told_at == 0]
    assert {o["viewed"]["section_pages"] for o in out} == {told_at}


def test_dropped_context_writes_its_marker_for_its_turn_and_is_not_left_to_atexit(tmp_path):
    from sherpa.mcp_http.keys import ContextRegistry
    key = _issue({"SHERPA_MCP_CALL_LOG_DIR": str(tmp_path), "SHERPA_MCP_TURN_ID": "t2"})
    reg = ContextRegistry()
    before = atexit._ncallbacks()
    entry = reg.entry_for(key, mcp_keys.lookup_key(key)["id"], "s1")
    M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "ripgrep_search", "arguments": {"query": "TAX-RATE"}}}, entry.ctx)
    assert atexit._ncallbacks() == before
    entry.ctx.call_log_writer._marker_dirty = True
    mcp_keys.revoke_key(key)
    reg.sweep()
    rows = [json.loads(l) for f in tmp_path.glob("calls-*.jsonl") for l in f.read_text(encoding="utf-8").splitlines()]
    marker = [r for r in rows if r.get("kind") == "seq_marker"]
    assert len(marker) == 1 and marker[0]["turn"] == "t2" and marker[0]["last_seq"] == 1


def _registry_asking_the_db(monkeypatch, meanwhile):
    """片付けが DB に聞いている間に `meanwhile` を挟む台帳。"""
    from sherpa.mcp_http.keys import ContextRegistry
    reg = ContextRegistry()
    old = _issue()
    reg.entry_for(old, mcp_keys.lookup_key(old)["id"], "s-old")
    real = mcp_keys.live_key_ids

    def during_query(ids):
        live = real(ids)
        meanwhile(reg)
        return live

    monkeypatch.setattr(mcp_keys, "live_key_ids", during_query)
    return reg


def test_sweep_keeps_a_context_made_while_it_asks_the_db(monkeypatch):
    key = _issue()
    key_id = mcp_keys.lookup_key(key)["id"]
    made = {}
    reg = _registry_asking_the_db(monkeypatch, lambda r: made.update(entry=r.entry_for(key, key_id, "s-new")))
    assert reg.sweep() == 0
    assert made["entry"].closed is False and len(reg) == 2


def test_sweep_does_not_forget_a_key_closed_while_it_asks_the_db(monkeypatch):
    key = _issue()
    key_id = mcp_keys.lookup_key(key)["id"]
    reg = _registry_asking_the_db(monkeypatch, lambda r: r.close_key(key_id))
    reg.sweep()
    with pytest.raises(PermissionError, match="閉じられました"):
        reg.entry_for(key, key_id, "s1")


@contextlib.contextmanager
def _window_sweeping_every(interval: float):
    port = _free_port()
    app = S.create_app(port, pool_size=0)
    app.state.registry._sweep_interval = interval
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    assert srv.started
    try:
        yield port
    finally:
        srv.should_exit = True
        t.join(timeout=15)


def _set_key_row(key, assignment: str) -> None:
    with store._connect() as c:
        c.execute(f"UPDATE mcp_keys SET {assignment} WHERE key_hash = %s", (mcp_keys.hash_key(key),))


def _key_row_exists(key) -> bool:
    with store._connect() as c:
        return c.execute("SELECT 1 FROM mcp_keys WHERE key_hash = %s", (mcp_keys.hash_key(key),)).fetchone() is not None


def _wait_until(cond, timeout=10.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.05)


def test_the_sweeper_removes_old_key_rows_and_keeps_recent_and_live_ones(window):
    old_revoked, old_expired, recent_revoked, live = _issue(), _issue(), _issue(), _issue()
    _set_key_row(old_revoked, "revoked_at = now() - interval '2 days'")
    _set_key_row(old_expired, "expires_at = now() - interval '2 days'")
    _set_key_row(recent_revoked, "revoked_at = now() - interval '1 hour'")
    with _window_sweeping_every(0.05) as port:
        assert _post(port, live).status_code == 200
        _wait_until(lambda: not _key_row_exists(old_revoked) and not _key_row_exists(old_expired))
        assert _post(port, live).status_code == 200
    assert not _key_row_exists(old_revoked) and not _key_row_exists(old_expired)
    assert _key_row_exists(recent_revoked) and _key_row_exists(live)


def test_a_db_failure_while_purging_old_keys_is_logged_without_secrets_and_the_sweeper_goes_on(
        window, monkeypatch, caplog):
    key = _issue()
    calls = []

    def failing(*a, **k):
        calls.append(1)
        raise psycopg.OperationalError(f"connection failed for {key}")
    monkeypatch.setattr(mcp_keys, "purge_stale", failing)
    monkeypatch.setattr(S, "PURGE_INTERVAL_SEC", 0.0)
    with caplog.at_level(logging.WARNING, logger="sherpa.mcp_http.keys"), _window_sweeping_every(0.05) as port:
        _wait_until(lambda: len(calls) >= 3)
        assert _post(port, key).status_code == 200
    warned = [r.getMessage() for r in caplog.records if r.name == "sherpa.mcp_http.keys"]
    assert len(calls) >= 3 and warned
    assert all(key not in w and "u1" not in w for w in warned)


def test_a_db_failure_while_sweeping_is_logged_without_secrets_and_keeps_the_contexts(monkeypatch, caplog):
    from sherpa.mcp_http.keys import ContextRegistry
    key = _issue()
    reg = ContextRegistry()
    reg.entry_for(key, mcp_keys.lookup_key(key)["id"], "s1")

    def failing(ids):
        raise psycopg.OperationalError(f"connection failed for {key}")
    monkeypatch.setattr(mcp_keys, "live_key_ids", failing)
    with caplog.at_level(logging.WARNING, logger="sherpa.mcp_http.keys"):
        assert reg.sweep() == 0
    warned = [r.getMessage() for r in caplog.records if r.name == "sherpa.mcp_http.keys"]
    assert len(warned) == 1 and key not in warned[0] and "u1" not in warned[0] and len(reg) == 1
