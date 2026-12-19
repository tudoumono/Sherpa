"""道具のサーバーの HTTP の窓口の混み具合の上限: 待ち行列・プロセスのプール・rg の同時の本数を、本物の HTTP（127.0.0.1）で確かめる。DB 到達不能なら skip。"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import multiprocessing
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")

import httpx2
import psycopg
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from sherpa import grep_tool, mcp_context, mcp_server as M, path_rules, rg_search, store, tool_call_log, tool_dispatch
from sherpa.mcp_http import keys as K, limits, pool as P, server as S
from sherpa.store import mcp_keys

pytestmark = pytest.mark.usefixtures("real_mcp_window")  # 本物の窓口・鍵の台帳を確かめる（共通の偽物を当てない）


@pytest.fixture(scope="module", autouse=True)
def _db():
    try:
        with store._connect(connect_timeout=5) as c:
            c.execute("SELECT 1")
    except psycopg.OperationalError as e:
        pytest.skip(f"DB down: {e}")
    store.init_schema()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def serve(**kw):
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(S.create_app(port, **kw), host="127.0.0.1", port=port, log_level="warning"))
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
        t.join(timeout=30)


def _issue(user="u1", ctx=None):
    ctx = ctx or {}
    if "SHERPA_MCP_SCOPE" not in ctx:   # 範囲の指定が無い鍵は未選択（共有資料を見ない）。道具の動きを見る試験は全体を明示する
        ctx = {"SHERPA_MCP_SCOPE_ALL": "1", **ctx}
    return mcp_keys.issue_key(ctx, user_id=user, world="v1", ttl_sec=300)


async def _call(port, key, name, args):
    client = httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}, trust_env=False)
    async with streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=client) as (r, w):
        async with ClientSession(r, w) as session:
            await session.initialize()
            res = await session.call_tool(name, args)
            return json.loads(res.content[0].text), res.is_error


def call_all(port, jobs):
    """jobs = [(key, name, args, 開始までの待ち秒)] を同時に投げ、結果を並びのまま返す。"""
    async def one(key, name, args, delay):
        await asyncio.sleep(delay)
        return await _call(port, key, name, args)

    async def go():
        return await asyncio.gather(*(one(*j) for j in jobs))
    return asyncio.run(go())


class SlowTool:
    """道具の本体の差し替え（重い処理の代わり）。同時に走った数・開始の順・渡された期限を控える。"""

    def __init__(self, seconds=0.3, slow_seconds=1.5):
        self.seconds, self.slow_seconds, self.running, self.peak = seconds, slow_seconds, 0, 0
        self.starts: list[str] = []
        self.deadlines: dict[str, float] = {}
        self._lock = threading.Lock()

    def __call__(self, name, args, world, scope_paths, deadline=None, **kw):
        q = args["query"]
        with self._lock:
            self.running += 1
            self.peak = max(self.peak, self.running)
            self.starts.append(q)
            self.deadlines[q] = deadline - time.monotonic()
        try:
            time.sleep(self.seconds if not q.startswith("slow") else self.slow_seconds)
        finally:
            with self._lock:
                self.running -= 1
        return {"hits": [], "query": q}, set(), [], []


def test_concurrent_calls_never_exceed_the_limit(monkeypatch):
    tool = SlowTool()
    monkeypatch.setattr(tool_dispatch, "run_tool", tool)
    with serve(max_inflight=2, pool_size=0) as port:
        keys = [_issue(f"user{i}") for i in range(6)]
        out = call_all(port, [(k, "ripgrep_search", {"query": f"q{i}"}, 0) for i, k in enumerate(keys)])
    assert all(not err for _, err in out)
    assert tool.peak == 2 and len(tool.starts) == 6


def test_a_heavy_user_does_not_starve_another_user(monkeypatch):
    tool = SlowTool(0.4)
    monkeypatch.setattr(tool_dispatch, "run_tool", tool)
    with serve(max_inflight=1, pool_size=0) as port:
        heavy = [_issue("heavy") for _ in range(5)]
        light = _issue("light")
        jobs = [(k, "ripgrep_search", {"query": f"h{i}"}, 0.0 if i == 0 else 0.1) for i, k in enumerate(heavy)]
        jobs.append((light, "ripgrep_search", {"query": "light"}, 0.5))
        call_all(port, jobs)
    assert tool.starts.index("light") <= 3   # 順番どおり（FIFO）なら最後の 5 番目


def test_waiting_past_the_deadline_returns_busy_without_running_the_tool_and_a_retry_works(monkeypatch):
    tool = SlowTool()
    monkeypatch.setattr(tool_dispatch, "run_tool", tool)
    ctx = {"SHERPA_MCP_TOOL_DEADLINE_SEC": "1"}
    with serve(max_inflight=1, pool_size=0) as port:
        k1, k2 = _issue("a", ctx), _issue("b", ctx)
        (first, _), (second, err) = call_all(port, [(k1, "ripgrep_search", {"query": "slow-1"}, 0),
                                                    (k2, "ripgrep_search", {"query": "retry-me"}, 0.3)])
        assert first["query"] == "slow-1"
        assert err and second["error"] == limits.BUSY_ERROR and "もう一度" in second["notice"]
        assert "retry-me" not in tool.starts
        (again, err2), = call_all(port, [(k2, "ripgrep_search", {"query": "retry-me"}, 0)])
    assert not err2 and again["query"] == "retry-me"   # 重複として断られない


def test_the_time_spent_waiting_counts_against_the_tool_deadline(monkeypatch):
    tool = SlowTool(1.0)
    monkeypatch.setattr(tool_dispatch, "run_tool", tool)
    ctx = {"SHERPA_MCP_TOOL_DEADLINE_SEC": "5"}
    with serve(max_inflight=1, pool_size=0) as port:
        k1, k2 = _issue("a", ctx), _issue("b", ctx)
        call_all(port, [(k1, "ripgrep_search", {"query": "first"}, 0), (k2, "ripgrep_search", {"query": "second"}, 0.3)])
    assert tool.deadlines["first"] > 4.5 and tool.deadlines["second"] < 4.5


def test_tools_list_is_not_queued_behind_a_running_call(monkeypatch):
    monkeypatch.setattr(tool_dispatch, "run_tool", SlowTool())

    async def listing(port, key):
        await asyncio.sleep(0.4)
        client = httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}, trust_env=False)
        async with streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=client) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                t0 = time.monotonic()
                tools = await session.list_tools()
                return len(tools.tools), time.monotonic() - t0

    async def go(port):
        busy = asyncio.create_task(_call(port, _issue("a"), "ripgrep_search", {"query": "slow-x"}))
        listed = await listing(port, _issue("b"))
        await busy
        return listed
    with serve(max_inflight=1, pool_size=0) as port:
        count, took = asyncio.run(go(port))
    assert count > 0 and took < 1.0


def _stdio(ctx_env, calls):
    scope_env = {} if "SHERPA_MCP_SCOPE" in ctx_env else {"SHERPA_MCP_SCOPE_ALL": "1"}
    ctx = mcp_context.McpContext({"SHERPA_MCP_WORLD": "v1", **scope_env, **ctx_env})
    out = []
    for name, args in calls:
        resp = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": name, "arguments": args}}, ctx)["result"]
        out.append((json.loads(resp["content"][0]["text"]), resp["isError"]))
    return out


def test_results_from_the_pool_equal_stdio_results_including_paging_state():
    calls = [("ripgrep_search", {"query": "TAX-RATE"}), ("folder_tree", {"depth": 2}),
             ("glob_search", {"pattern": "**/*.md"})]
    want = _stdio({}, calls)
    with serve(max_inflight=2, pool_size=2) as port:
        key = _issue()

        async def seq():
            return [await _call(port, key, n, a) for n, a in calls]
        got = asyncio.run(seq())
    assert got == want


def test_exclusion_rules_hold_inside_the_pool_child_when_the_key_has_no_copy(monkeypatch):
    rules = {"v1": [{"path": "4期/03_開発", "kind": "exclude"}]}
    monkeypatch.setattr(path_rules, "snapshot_env",
                        lambda world, rules_=None: {path_rules.ENV_KEY: json.dumps(rules)})
    with serve(max_inflight=2, pool_size=1) as port:
        (body, _), = call_all(port, [(_issue(), "ripgrep_search", {"query": "TAX-RATE"}, 0)])
    paths = [h.get("rel_path") or h["doc_id"] for h in body["hits"]]
    assert paths and not any(p.startswith("4期/03_開発") for p in paths)
    unfiltered = _stdio({}, [("ripgrep_search", {"query": "TAX-RATE"})])[0][0]["hits"]
    assert any((h.get("rel_path") or h["doc_id"]).startswith("4期/03_開発") for h in unfiltered)


def test_unreadable_rules_stop_the_tool_with_the_pool_too(monkeypatch):
    def boom(world, rules_=None):
        raise path_rules.PathRulesUnavailable("x")
    monkeypatch.setattr(path_rules, "snapshot_env", boom)
    with serve(max_inflight=2, pool_size=1) as port:
        (body, err), = call_all(port, [(_issue(), "ripgrep_search", {"query": "TAX-RATE"}, 0)])
    assert err and body == {"error": path_rules.UNAVAILABLE_ERROR_CODE}


def test_no_pool_children_remain_after_the_window_stops():
    with serve(max_inflight=2, pool_size=2) as port:
        call_all(port, [(_issue(f"u{i}"), "ripgrep_search", {"query": "TAX-RATE"}, 0) for i in range(2)])
        assert multiprocessing.active_children()
    assert not multiprocessing.active_children()


def _children(pid: int) -> list[int]:
    out = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()
    return [int(x) for x in out]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_sigterm_leaves_no_pool_children():
    port = _free_port()
    env = {**os.environ, "SHERPA_MCP_HTTP_PORT": str(port), "SHERPA_MCP_POOL_SIZE": "2"}
    proc = subprocess.Popen([sys.executable, "-m", "sherpa.mcp_http"], env=env, cwd=Path(__file__).parents[2],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(200):
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
            time.sleep(0.1)
        call_all(port, [(_issue(), "ripgrep_search", {"query": "TAX-RATE"}, 0)])
        kids = _children(proc.pid)
        assert kids
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=40)
        deadline = time.time() + 10
        while time.time() < deadline and any(_alive(k) for k in kids):
            time.sleep(0.2)
        assert not any(_alive(k) for k in kids)
    finally:
        if proc.poll() is None:
            proc.kill()


def test_rg_runs_never_exceed_the_limit_and_get_a_thread_count(monkeypatch):
    lock, state, cmds = threading.Lock(), {"now": 0, "peak": 0}, []

    def fake_run(cmd, budget, unreadable, unreadable_dirs=None, cwd=None):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
            cmds.append(cmd)
        time.sleep(0.3)
        with lock:
            state["now"] -= 1
        return iter(())

    monkeypatch.setattr(rg_search, "_run_rg", fake_run)
    with serve(max_inflight=6, pool_size=0, rg_max=2) as port:
        out = call_all(port, [(_issue(f"u{i}"), "ripgrep_search", {"query": f"zz{i}"}, 0) for i in range(6)])
    assert all(not err for _, err in out)
    assert 1 <= state["peak"] <= 2
    assert all(c[1] == "-j" and int(c[2]) == limits.rg_threads(2) for c in cmds)


def test_rg_is_started_as_before_without_a_window_limit():
    assert rg_search._LIMIT is None
    with rg_search.limited(None) as extra:
        assert extra == []


def test_fair_gate_rotates_users_and_drops_timed_out_waiters():
    async def go():
        gate = limits.FairGate(1)
        order = []
        assert await gate.acquire("a", 1)

        async def take(user, tag):
            if await gate.acquire(user, 5):
                order.append(tag)
                gate.release()

        tasks = [asyncio.create_task(take("a", "a1")), asyncio.create_task(take("a", "a2")),
                 asyncio.create_task(take("b", "b1"))]
        await asyncio.sleep(0.05)
        assert await gate.acquire("c", 0.05) is False and gate.running == 1
        gate.release()
        await asyncio.gather(*tasks)
        return order, gate.running
    order, running = asyncio.run(go())
    assert order == ["a1", "b1", "a2"] and running == 0


def _row_summary(rows):
    return [(r["tool"], r.get("status"), r.get("error_kind") or r.get("error")) for r in rows]


def test_a_busy_call_leaves_a_call_log_row_so_no_shortfall_is_counted(monkeypatch, tmp_path):
    monkeypatch.setattr(tool_dispatch, "run_tool", SlowTool())
    ctx = {"SHERPA_MCP_TOOL_DEADLINE_SEC": "1", "SHERPA_MCP_CALL_LOG_DIR": str(tmp_path), "SHERPA_MCP_TURN_ID": "tb",
           "SHERPA_MCP_ATTEMPT_NO": "1"}
    with serve(max_inflight=1, pool_size=0) as port:
        k1, k2 = _issue("a", ctx), _issue("a", ctx)
        out = call_all(port, [(k1, "ripgrep_search", {"query": "slow-1"}, 0), (k1, "ripgrep_search", {"query": "x2"}, 0.3)])
    assert out[1][0]["error"] == limits.BUSY_ERROR
    merged = tool_call_log.merge_call_logs(tmp_path, "tb")
    assert len(merged.rows) == 2 and merged.duplicate_rows == 0
    busy = [r for r in merged.rows if r["tool"] == "ripgrep_search" and r.get("args", {}).get("query") == "x2"]
    assert len(busy) == 1 and busy[0]["status"] == "error" and limits.BUSY_ERROR in json.dumps(busy[0], ensure_ascii=False)
    assert len({r["call_id"] for r in merged.rows}) == 2
    tool_call_log.count_parent_shortfall(merged, {1: ["ripgrep_search", "ripgrep_search"]})
    assert merged.parent_shortfall == 0


def test_the_same_call_three_times_through_the_window_runs_each_time_and_the_log_numbers_them(monkeypatch, tmp_path):
    tool = SlowTool(0.0)
    monkeypatch.setattr(tool_dispatch, "run_tool", tool)
    ctx = {"SHERPA_MCP_CALL_LOG_DIR": str(tmp_path), "SHERPA_MCP_TURN_ID": "tr", "SHERPA_MCP_ATTEMPT_NO": "1"}
    with serve(max_inflight=1, pool_size=0) as port:
        key = _issue("a", ctx)
        out = [asyncio.run(_call(port, key, "ripgrep_search", {"query": "same"})) for _ in range(3)]
    assert [err for _, err in out] == [False, False, False] and [b["query"] for b, _ in out] == ["same"] * 3
    assert tool.starts == ["same"] * 3
    merged = tool_call_log.merge_call_logs(tmp_path, "tr")
    assert [r["repeat"] for r in merged.rows] == [1, 2, 3]


def test_too_little_time_left_after_the_wait_returns_busy_and_a_retry_works(monkeypatch):
    tool = SlowTool(0.1, slow_seconds=4.8)
    monkeypatch.setattr(tool_dispatch, "run_tool", tool)
    ctx = {"SHERPA_MCP_TOOL_DEADLINE_SEC": "5"}
    with serve(max_inflight=1, pool_size=0) as port:
        k1, k2 = _issue("a", ctx), _issue("b", ctx)
        (_, _), (second, err) = call_all(port, [(k1, "ripgrep_search", {"query": "slow-1"}, 0),
                                                (k2, "ripgrep_search", {"query": "retry-me"}, 0.1)])
        assert err and second["error"] == limits.BUSY_ERROR and "retry-me" not in tool.starts
        (again, err2), = call_all(port, [(k2, "ripgrep_search", {"query": "retry-me"}, 0)])
    assert not err2 and again["query"] == "retry-me"


def _ok_payload(**result):
    return {"result": result, "page_tokens": [], "after_ingest_walks": {}, "hit_scores": [], "hit_ranks": []}


def crash_child(env, state, name, args, world, scope, kwargs, deadline):
    rg_search._LIMIT[0].acquire()
    os._exit(1)


def probe_child(env, state, name, args, world, scope, kwargs, deadline):
    with rg_search.limited(rg_search.Budget(3)) as extra:
        return _ok_payload(extra=extra)


def stuck_child(env, state, name, args, world, scope, kwargs, deadline):
    with open(args["marker"], "a", encoding="utf-8") as f:
        f.write(args["tag"] + "\n")
    time.sleep(args["hold"])
    return _ok_payload(tag=args["tag"])


def dying_child(env, state, name, args, world, scope, kwargs, deadline):
    # 全員が同じプールで処理中になるまで、正常終了も異常終了もさせない。
    ready = Path(args["ready"])
    (ready / str(args["index"])).touch()
    if args["index"] == 0:
        while time.monotonic() < deadline:
            if (ready / "1").exists() and (ready / "2").exists():
                os._exit(1)
            time.sleep(0.01)
        raise AssertionError("残りの2件が開始しなかった")
    time.sleep(max(0, deadline - time.monotonic()))
    raise AssertionError("子の異常終了で実行中の呼び出しが中断されなかった")


@pytest.mark.slow
def test_every_call_lost_to_one_dying_child_is_retryable_and_the_next_runs_in_a_new_pool(monkeypatch, tmp_path):
    stop, one_at_a_time = P.ToolPool._stop, threading.Lock()

    def stop_in_turn(executor):   # 起きた順に 1 件ずつ止めに入る（先の停止が済んでから次が入る）
        with one_at_a_time:
            stop(executor)
    monkeypatch.setattr(P.ToolPool, "_stop", staticmethod(stop_in_turn))
    pool = P.ToolPool(3, 100, 1, child=dying_child)
    run = pool.runner(mcp_context.McpContext({}))
    outcomes: dict[int, BaseException | None] = {}

    def call(i):
        try:
            run("x", {"ready": str(tmp_path), "index": i}, "v1", None, deadline=time.monotonic() + 10)
            outcomes[i] = None
        except BaseException as e:
            outcomes[i] = e

    threads = [threading.Thread(target=call, args=(i,)) for i in range(3)]
    try:
        # 追加直後の子は終了監視にまだ含まれないことがある。最初の子を異常終了させる。
        threads[0].start()
        until = time.monotonic() + 10
        while not (tmp_path / "0").exists():
            if not threads[0].is_alive() or time.monotonic() >= until:
                pytest.fail(f"最初の子が開始しなかった: {outcomes}")
            time.sleep(0.01)
        for t in threads[1:]:
            t.start()
        for t in threads:
            t.join(30)
        broken = pool._executor
        pool._child = probe_child
        again = run("x", {}, "v1", None, deadline=time.monotonic() + 10)[0]
    finally:
        pool.shutdown()
    assert all(isinstance(e, P.PoolFailure) for e in outcomes.values()), outcomes
    assert len(outcomes) == 3 and broken is None and again["extra"][0] == "-j"


def test_rg_slots_come_back_after_a_pool_child_dies_holding_one():
    pool = P.ToolPool(1, 100, 1, child=crash_child)
    run = pool.runner(mcp_context.McpContext({}))
    try:
        with pytest.raises(RuntimeError):
            run("x", {}, "v1", None, deadline=time.monotonic() + 10)
        pool._child = probe_child
        result = run("x", {}, "v1", None, deadline=time.monotonic() + 10)[0]
    finally:
        pool.shutdown()
    assert result["extra"][0] == "-j"


def test_a_call_abandoned_while_queued_never_runs_in_a_child_and_the_next_returns_in_time(monkeypatch, tmp_path):
    monkeypatch.setattr(P, "RESULT_GRACE_SEC", 0.3)
    marker = tmp_path / "ran.txt"
    pool = P.ToolPool(1, 100, 1, child=stuck_child)
    run = pool.runner(mcp_context.McpContext({}))
    results = {}

    def call(tag, hold):
        t0 = time.monotonic()
        try:
            run("x", {"marker": str(marker), "tag": tag, "hold": hold}, "v1", None, deadline=t0 + 2)
            results[tag] = ("ok", time.monotonic() - t0)
        except grep_tool.GrepDeadlineExceeded:
            results[tag] = ("deadline", time.monotonic() - t0)

    try:
        first = threading.Thread(target=call, args=("first", 5))
        first.start()
        time.sleep(0.5)
        call("second", 0)
        first.join()
        time.sleep(1.0)   # 子が空いた後に、取り消した呼び出しが走らないことを見る
    finally:
        pool.shutdown()
    assert results["second"][0] == "deadline" and results["second"][1] < 3.0
    assert marker.read_text(encoding="utf-8").split() == ["first"]


def test_the_child_does_not_run_a_tool_whose_absolute_deadline_has_passed(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("ran")
    monkeypatch.setattr(tool_dispatch, "run_tool", boom)
    out = P._child_run({}, {"page_tokens": [], "after_ingest_walks": {}}, "x", {}, "v1", None, {}, time.monotonic() - 1)
    assert out == {"exc": "deadline"}


def _kill_idle_children(pool):
    executor = pool._executor
    for p in list(executor._processes.values()):
        os.kill(p.pid, signal.SIGKILL)
    for _ in range(100):
        if executor._broken:
            return
        time.sleep(0.05)
    raise AssertionError("pool did not notice the dead child")


def test_a_pool_whose_idle_child_died_is_rebuilt_for_the_next_call():
    pool = P.ToolPool(1, 100, 1, child=probe_child)
    run = pool.runner(mcp_context.McpContext({}))
    try:
        assert run("x", {}, "v1", None, deadline=time.monotonic() + 10)[0]["extra"][0] == "-j"
        _kill_idle_children(pool)
        assert run("x", {}, "v1", None, deadline=time.monotonic() + 10)[0]["extra"][0] == "-j"
    finally:
        pool.shutdown()


def test_a_call_lost_to_a_dying_child_is_retryable():
    pool = P.ToolPool(1, 100, 1, child=crash_child)
    ctx = mcp_context.McpContext({"SHERPA_MCP_WORLD": "v1"})
    entry = K.Entry(1, time.time() + 100, ctx)
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "ripgrep_search", "arguments": {"query": "once"}}}

    def body(resp):
        return json.loads(resp["result"]["content"][0]["text"])
    try:
        first = S._call_tool_sync(entry, req, 0.0, pool)
        assert first["result"]["isError"] and body(first)["error"] == limits.POOL_FAILED_ERROR
        pool._child = probe_child
        again = S._call_tool_sync(entry, req, 0.0, pool)
    finally:
        pool.shutdown()
    assert not again["result"]["isError"] and "extra" in body(again)


ORDER_FILE_ENV = "TEST_MCP_POOL_ORDER_FILE"


def order_child(env, state, name, args, world, scope, kwargs, deadline):
    with open(os.environ[ORDER_FILE_ENV], "a", encoding="utf-8") as f:
        f.write(args["query"] + "\n")
    time.sleep(0.4)
    return _ok_payload(query=args["query"])


def quick_child(env, state, name, args, world, scope, kwargs, deadline):
    return _ok_payload(tag="ran")


@pytest.mark.slow
def test_a_pool_smaller_than_the_inflight_limit_still_rotates_users(monkeypatch, tmp_path):
    order = tmp_path / "order.txt"
    monkeypatch.setenv(ORDER_FILE_ENV, str(order))
    monkeypatch.setattr(S, "ToolPool", lambda *a, **kw: P.ToolPool(*a, child=order_child, **kw))
    with serve(max_inflight=8, pool_size=1) as port:
        heavy = [_issue("heavy") for _ in range(4)]
        jobs = [(k, "ripgrep_search", {"query": f"h{i}"}, 0.0 if i == 0 else 0.1) for i, k in enumerate(heavy)]
        jobs.append((_issue("light"), "ripgrep_search", {"query": "light"}, 0.5))
        out = call_all(port, jobs)
    assert all(not err for _, err in out), out
    assert order.read_text(encoding="utf-8").split().index("light") <= 2   # 子の空きを来た順に待つなら最後の 5 番目


@pytest.mark.slow
def test_a_pool_left_without_a_child_after_the_task_limit_is_swapped_after_a_timeout(monkeypatch):
    # CPython 3.12 の、上限の回数で抜けた子の代わりを作らない動きを再現する
    monkeypatch.setattr(concurrent.futures.ProcessPoolExecutor, "_replace_dead_worker",
                        concurrent.futures.ProcessPoolExecutor._adjust_process_count, raising=False)
    monkeypatch.setattr(P, "RESULT_GRACE_SEC", 0.3)
    pool = P.ToolPool(1, 4, 1, child=quick_child)
    run = pool.runner(mcp_context.McpContext({}))
    outcomes: list[str] = []

    def call():
        try:
            run("x", {}, "v1", None, deadline=time.monotonic() + 4)
            outcomes.append("ok")
        except grep_tool.GrepDeadlineExceeded:
            outcomes.append("deadline")

    try:
        threads = [threading.Thread(target=call) for _ in range(5)]   # 同時に積むと、抜けた子の代わりが作られない
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        again = run("x", {}, "v1", None, deadline=time.monotonic() + 4)[0]
    finally:
        pool.shutdown()
    assert sorted(outcomes) == ["deadline", "ok", "ok", "ok", "ok"]
    assert again == {"tag": "ran"}


def sleepy_child(env, state, name, args, world, scope, kwargs, deadline):
    time.sleep(args["hold"])
    return _ok_payload(tag=args["tag"])


@pytest.mark.slow
def test_a_timeout_in_a_pool_whose_children_start_on_demand_does_not_fail_another_running_call(monkeypatch):
    monkeypatch.setattr(P, "RESULT_GRACE_SEC", 0.3)
    pool = P.ToolPool(4, 100, 1, child=sleepy_child)   # 子は呼び出しに応じて作られ、同時 2 件ならプールの数より少ない
    run = pool.runner(mcp_context.McpContext({}))
    outcomes: dict[str, str] = {}

    def call(tag, hold, budget):
        try:
            outcomes[tag] = run("x", {"tag": tag, "hold": hold}, "v1", None, deadline=time.monotonic() + budget)[0]["tag"]
        except Exception as e:
            outcomes[tag] = type(e).__name__

    try:
        threads = [threading.Thread(target=call, args=("long", 2.0, 30)),
                   threading.Thread(target=call, args=("short", 10.0, 0.5))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
    finally:
        pool.shutdown()
    assert outcomes == {"long": "long", "short": "GrepDeadlineExceeded"}


def test_an_executor_already_shut_down_elsewhere_is_counted_and_stopped_without_an_error():
    pool = P.ToolPool(1, 100, 1, child=quick_child)
    executor = pool._get()
    executor.shutdown(wait=False)
    try:
        assert pool._short_of_children(executor)
        P.ToolPool._stop(executor)
    finally:
        pool.shutdown()


def test_a_call_queued_when_its_key_is_closed_does_not_run_or_recreate_the_log_dir(monkeypatch, tmp_path):
    tool = SlowTool(0.1, slow_seconds=1.5)
    monkeypatch.setattr(tool_dispatch, "run_tool", tool)
    log_a, log_b = tmp_path / "a", tmp_path / "b"
    ka = _issue("a", {"SHERPA_MCP_CALL_LOG_DIR": str(log_a), "SHERPA_MCP_TURN_ID": "ta"})
    kb = _issue("b", {"SHERPA_MCP_CALL_LOG_DIR": str(log_b), "SHERPA_MCP_TURN_ID": "tb"})

    async def go(port):
        async def late_close():
            await asyncio.sleep(0.8)
            async with httpx2.AsyncClient(trust_env=False) as c:
                return await c.post(f"http://127.0.0.1:{port}/close", headers={"Authorization": f"Bearer {kb}"})

        async def queued():
            await asyncio.sleep(0.3)
            return await _call(port, kb, "ripgrep_search", {"query": "queued"})
        return await asyncio.gather(_call(port, ka, "ripgrep_search", {"query": "slow-a"}), queued(), late_close(),
                                    return_exceptions=True)
    with serve(max_inflight=1, pool_size=0) as port:
        out = asyncio.run(go(port))
    assert out[2].status_code == 200 and out[2].json()["closed"] == 1
    assert "queued" not in tool.starts
    assert not log_b.exists()


@pytest.mark.slow
def test_a_pool_child_starts_without_the_graph_driver():
    code = ("import sys\nfrom sherpa import mcp_server, tool_dispatch\n"
            "print(sorted(n for n in ('neo4j', 'pandas', 'numpy') if n in sys.modules))")
    out = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parents[2], capture_output=True, text=True,
                         timeout=120, check=True)
    assert out.stdout.strip() == "[]"


# ---- 待つだけの道具（`limits.WAITING_TOOLS`）は枠とプールを使わず・鍵ごとに 1 件・待ちの間は文脈の錠を持たない ----

class WaitingTool:
    """`pdf_page_ocr` の本体の差し替え（`seconds` 秒か止める合図まで待つ）。ほかの道具は `SlowTool` の速い形。"""

    def __init__(self, seconds=1.5):
        self.seconds, self.ends, self.other = seconds, [], SlowTool(0.05)

    def __call__(self, name, args, world, scope_paths, deadline=None, should_stop=None, **kw):
        if name != "pdf_page_ocr":
            return self.other(name, args, world, scope_paths, deadline=deadline, **kw)
        started = time.monotonic()
        end = started + self.seconds   # 期限より長く持つ偽物（同じ鍵の 2 つ目を期限切れにするため）
        while time.monotonic() < end and not (should_stop and should_stop()):
            time.sleep(0.02)
        self.ends.append(time.monotonic() - started)
        return {"doc_id": args["doc_id"], "page": args["page"], "text": "読めた"}, set(), [], []


_OCR = ("pdf_page_ocr", {"doc_id": "a.pdf", "page": 1})


@pytest.mark.slow
def test_a_waiting_call_takes_no_queue_slot_or_pool_child(monkeypatch):
    monkeypatch.setattr(tool_dispatch, "run_tool", WaitingTool(1.5))
    with serve(max_inflight=1, pool_size=1) as port:
        (waited, err1), (other, err2) = call_all(port, [(_issue("a"), *_OCR, 0),
                                                        (_issue("b"), "ripgrep_search", {"query": "q"}, 0.3)])
        assert not err1 and waited["text"] == "読めた"
        assert not err2 and "hits" in other


@pytest.mark.slow
def test_a_second_page_of_the_same_key_waits_and_is_busy_at_its_deadline(monkeypatch):
    tool = WaitingTool(2.5)
    monkeypatch.setattr(tool_dispatch, "run_tool", tool)
    key = _issue("a", {"SHERPA_MCP_TOOL_DEADLINE_SEC": "1.5"})
    with serve(max_inflight=8, pool_size=0) as port:
        (first, err1), (second, err2) = call_all(port, [(key, *_OCR, 0), (key, *_OCR, 0.2)])
    assert not err1 and first["text"] == "読めた"
    assert err2 and second["error"] == limits.BUSY_ERROR
    assert len(tool.ends) == 1


@pytest.mark.slow
def test_other_tools_of_the_same_answer_run_while_a_page_waits(monkeypatch):
    monkeypatch.setattr(tool_dispatch, "run_tool", WaitingTool(2.0))
    key = _issue("a")

    async def go(port):
        waiting = asyncio.create_task(_call(port, key, *_OCR))
        await asyncio.sleep(0.3)
        t0 = time.monotonic()
        other = await _call(port, key, "ripgrep_search", {"query": "q"})
        took = time.monotonic() - t0
        return other, took, waiting.done(), await waiting
    with serve(max_inflight=8, pool_size=0) as port:
        (other, err), took, done_before, (waited, _) = asyncio.run(go(port))
    assert not err and other["query"] == "q" and took < 1.5 and not done_before and waited["text"] == "読めた"


def test_closing_the_key_ends_the_wait_and_the_close_is_not_held(monkeypatch, tmp_path):
    tool = WaitingTool(20.0)
    monkeypatch.setattr(tool_dispatch, "run_tool", tool)
    key = _issue("a", {"SHERPA_MCP_TOOL_DEADLINE_SEC": "30", "SHERPA_MCP_CALL_LOG_DIR": str(tmp_path),
                       "SHERPA_MCP_TURN_ID": "t1"})

    async def go(port):
        waiting = asyncio.create_task(_call(port, key, *_OCR))
        await asyncio.sleep(0.5)
        t0 = time.monotonic()
        async with httpx2.AsyncClient(trust_env=False) as c:
            closed = await c.post(f"http://127.0.0.1:{port}/close", headers={"Authorization": f"Bearer {key}"})
        took = time.monotonic() - t0
        result = await asyncio.gather(waiting, return_exceptions=True)
        return closed, took, result
    with serve(max_inflight=8, pool_size=0) as port:
        closed, took, _result = asyncio.run(go(port))
    assert closed.status_code == 200 and closed.json()["closed"] == 1 and took < 1.0
    assert tool.ends and tool.ends[0] < 2.0


def test_a_waiting_call_leaves_one_call_log_line_with_its_whole_time(monkeypatch, tmp_path):
    monkeypatch.setattr(tool_dispatch, "run_tool", WaitingTool(0.6))
    key = _issue("a", {"SHERPA_MCP_CALL_LOG_DIR": str(tmp_path), "SHERPA_MCP_TURN_ID": "t1"})
    with serve(max_inflight=8, pool_size=0) as port:
        call_all(port, [(key, *_OCR, 0)])
    rows = tool_call_log.merge_call_logs(tmp_path, "t1").rows
    assert [row["tool"] for row in rows] == ["pdf_page_ocr"] and rows[0]["ms"] >= 500


# ---- 同じ文脈（同じ MCP セッション）の並列の呼び出しは、枠を取る前に文脈ごとの順番を待つ ----

async def _session_calls(port, key, jobs):
    """jobs = [(name, args, 開始までの待ち秒)] を、1 つの MCP セッション（＝同じ文脈）から並べて投げる。
    結果は並びのまま (本文, isError, 終わった時刻)。断られた呼び出しの本文は None。"""
    async def one(session, name, args, delay):
        await asyncio.sleep(delay)
        try:
            res = await session.call_tool(name, args)
            body, err = json.loads(res.content[0].text), res.is_error
        except Exception:
            body, err = None, True
        return body, err, time.monotonic()

    out = []
    with contextlib.suppress(Exception):   # 鍵を閉じた後のセッションの片付けの失敗は見ない
        client = httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}, trust_env=False)
        async with streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=client) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                out = await asyncio.gather(*(one(session, *j) for j in jobs))
    return out


@pytest.mark.slow
def test_parallel_calls_of_one_context_hold_one_queue_slot_so_another_user_gets_through(monkeypatch):
    tool = SlowTool(0.3)
    monkeypatch.setattr(tool_dispatch, "run_tool", tool)
    mine, other = _issue("a"), _issue("b", {"SHERPA_MCP_TOOL_DEADLINE_SEC": "0.3"})

    async def go(port):
        return await asyncio.gather(
            _session_calls(port, mine, [("ripgrep_search", {"query": f"a{i}"}, 0) for i in range(4)]),
            _session_calls(port, other, [("ripgrep_search", {"query": "other"}, 0.2)]))
    with serve(max_inflight=2, pool_size=0) as port:
        same, ((body, err, _),) = asyncio.run(go(port))
    assert [e for _, e, _ in same] == [False] * 4
    assert not err and body["query"] == "other"


@pytest.mark.slow
def test_the_time_spent_waiting_for_the_turn_counts_against_the_tool_deadline(monkeypatch):
    tool = SlowTool(1.0)
    monkeypatch.setattr(tool_dispatch, "run_tool", tool)
    key = _issue("a", {"SHERPA_MCP_TOOL_DEADLINE_SEC": "5"})
    with serve(max_inflight=8, pool_size=0) as port:
        asyncio.run(_session_calls(port, key, [("ripgrep_search", {"query": f"p{i}"}, 0) for i in range(2)]))
    first, second = tool.starts
    assert tool.deadlines[first] > 4.5 and tool.deadlines[second] < 4.5


@pytest.mark.slow
def test_a_call_whose_turn_comes_past_its_deadline_is_busy_and_leaves_a_call_log_row(monkeypatch, tmp_path):
    tool = SlowTool()
    monkeypatch.setattr(tool_dispatch, "run_tool", tool)
    key = _issue("a", {"SHERPA_MCP_TOOL_DEADLINE_SEC": "1", "SHERPA_MCP_CALL_LOG_DIR": str(tmp_path),
                       "SHERPA_MCP_TURN_ID": "tb", "SHERPA_MCP_ATTEMPT_NO": "1"})
    with serve(max_inflight=8, pool_size=0) as port:
        (first, _, _), (second, err, _) = asyncio.run(_session_calls(port, key, [
            ("ripgrep_search", {"query": "slow-1"}, 0), ("ripgrep_search", {"query": "x2"}, 0.3)]))
    assert first["query"] == "slow-1"
    assert err and second["error"] == limits.BUSY_ERROR and "x2" not in tool.starts
    merged = tool_call_log.merge_call_logs(tmp_path, "tb")
    assert [(r["args"]["query"], r["status"]) for r in merged.rows] == [("slow-1", "ok"), ("x2", "error")]
    assert limits.BUSY_ERROR in json.dumps(merged.rows[1], ensure_ascii=False)


@pytest.mark.slow
def test_closing_the_key_refuses_the_calls_waiting_for_their_turn_at_once(monkeypatch, tmp_path):
    tool, slot_freed = SlowTool(0.1, slow_seconds=1.5), []

    def run(*a, **kw):
        try:
            return tool(*a, **kw)
        finally:
            slot_freed.append(time.monotonic())
    monkeypatch.setattr(tool_dispatch, "run_tool", run)
    log_b = tmp_path / "b"
    ka, kb = _issue("a"), _issue("b", {"SHERPA_MCP_CALL_LOG_DIR": str(log_b), "SHERPA_MCP_TURN_ID": "tb"})

    async def go(port):
        async def late_close():
            await asyncio.sleep(0.8)
            t0 = time.monotonic()
            async with httpx2.AsyncClient(trust_env=False) as c:
                closed = await c.post(f"http://127.0.0.1:{port}/close", headers={"Authorization": f"Bearer {kb}"})
            return closed, time.monotonic() - t0
        return await asyncio.gather(
            _call(port, ka, "ripgrep_search", {"query": "slow-a"}),
            _session_calls(port, kb, [("ripgrep_search", {"query": f"b{i}"}, 0.3) for i in range(3)]), late_close())
    with serve(max_inflight=1, pool_size=0) as port:
        _, waiting, (closed, took) = asyncio.run(go(port))
    assert closed.status_code == 200 and closed.json()["closed"] == 1 and took < 1.0
    assert len(waiting) == 3 and sum(end < slot_freed[0] for _, _, end in waiting) == 2   # 枠を待つ 1 件のほかは、枠が空く前に断られる
    assert tool.starts == ["slow-a"] and not log_b.exists()


@pytest.mark.slow
def test_a_waiting_call_and_normal_calls_of_one_context_do_not_hold_each_other_and_keep_their_own_rows(monkeypatch, tmp_path):
    monkeypatch.setattr(tool_dispatch, "run_tool", WaitingTool(1.2))
    key = _issue("a", {"SHERPA_MCP_CALL_LOG_DIR": str(tmp_path), "SHERPA_MCP_TURN_ID": "t1"})

    async def go(port):
        return await asyncio.gather(
            _session_calls(port, key, [(*_OCR, 0), ("ripgrep_search", {"query": "q1"}, 0.2),
                                       ("ripgrep_search", {"query": "q2"}, 0.2)]),
            _session_calls(port, _issue("b"), [("ripgrep_search", {"query": "other"}, 0.3)]))
    with serve(max_inflight=1, pool_size=0) as port:
        ((page, err0, page_end), (r1, err1, end1), (r2, err2, end2)), ((other, err3, other_end),) = asyncio.run(go(port))
    assert not (err0 or err1 or err2 or err3) and page["text"] == "読めた"
    assert (r1["query"], r2["query"], other["query"]) == ("q1", "q2", "other")
    assert max(end1, end2, other_end) < page_end   # 待ちの間に、同じ文脈のふつうの道具も別の利用者も通る
    took = {(r["tool"], r.get("args", {}).get("query")): r["ms"] for r in tool_call_log.merge_call_logs(tmp_path, "t1").rows}
    assert sorted(k[0] for k in took) == ["pdf_page_ocr", "ripgrep_search", "ripgrep_search"]
    assert max(took[("ripgrep_search", "q1")], took[("ripgrep_search", "q2")]) < 1000
    assert next(ms for (name, _), ms in took.items() if name == "pdf_page_ocr") >= 1000


def test_turn_line_passes_calls_in_order_and_one_that_gives_up_does_not_block_the_rest():
    async def go():
        line, order, gone = limits.TurnLine(), [], set()
        assert await line.acquire(lambda: False)

        async def take(tag):
            if await line.acquire(lambda: tag in gone):
                order.append(tag)
                line.release()
            else:
                order.append(tag + " refused")

        tasks = [asyncio.create_task(take(tag)) for tag in ("b", "c", "d")]
        await asyncio.sleep(0.05)
        gone.add("b")
        await asyncio.sleep(0.3)
        seen = list(order)
        line.release()
        await asyncio.gather(*tasks)
        return seen, order, line.held
    seen, order, held = asyncio.run(go())
    assert seen == ["b refused"] and order == ["b refused", "c", "d"] and held is False


def walks_child(env, state, name, args, world, scope, kwargs, deadline):
    got = sorted(str(k) for k in state.get("after_ingest_walks") or {})
    return {"result": {"got": got}, "page_tokens": [], "after_ingest_walks": {("v1", ("new",)): {"x.md"}},
            "hit_scores": [], "hit_ranks": []}


def test_the_walk_after_ingest_goes_to_and_from_the_child_only_for_the_listing_tools():
    pool = P.ToolPool(1, 100, 1, child=walks_child)
    ctx = mcp_context.McpContext({})
    held = {("v1", ("gen1",)): {"a.md"}}
    ctx.after_ingest_walks = dict(held)
    run = pool.runner(ctx)
    try:
        other = run("ripgrep_search", {"query": "x"}, "v1", None, deadline=time.monotonic() + 10)[0]
        assert other["got"] == [] and ctx.after_ingest_walks == held
        listed = run("list_docs", {"name_pattern": "x"}, "v1", None, deadline=time.monotonic() + 10)[0]
    finally:
        pool.shutdown()
    assert listed["got"] == [str(("v1", ("gen1",)))]
    assert ctx.after_ingest_walks == {("v1", ("new",)): {"x.md"}}
