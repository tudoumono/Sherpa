"""窓口の ASGI アプリ。公式 `mcp` の streamable HTTP で、tools/list と tools/call を `sherpa.mcp_server.handle` に鍵の文脈を渡して呼ぶ。
設計: docs/design/codex.md「MCP の道具」
"""
from __future__ import annotations

import json
import multiprocessing
import time
from contextlib import asynccontextmanager

import anyio
import anyio.to_thread
import mcp_types as types
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.lowlevel.server import Server
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import mcp_context, mcp_server, path_rules, rg_search
from ..store import mcp_keys
from .endpoint import CLOSE_PATH, HOST, port_from_env
from .keys import ATTEMPT_HEADER, PURGE_INTERVAL_SEC, ContextRegistry, KeyVerifier, parse_attempt_no, purge_stale_keys
from . import limits
from .pool import PoolFailure, ToolPool

def security_settings(port: int) -> TransportSecuritySettings:
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"127.0.0.1:{port}", f"localhost:{port}"],
        allowed_origins=[f"http://127.0.0.1:{port}", f"http://localhost:{port}"])


def _bearer(request: Request) -> str | None:
    value = request.headers.get("authorization", "")
    scheme, _, token = value.partition(" ")
    return (token.strip() or None) if scheme.lower() == "bearer" else None


def _close_route(registry: ContextRegistry, port: int):
    """閉じる口。同じ鍵のすべての文脈を、文脈の錠の中で印の行を書いてから捨て、終えてから返事をする。別の鍵は閉じられない。"""
    allowed = security_settings(port).allowed_hosts

    async def close(request: Request) -> JSONResponse:
        if request.headers.get("host") not in allowed:
            return JSONResponse({"error": "host_not_allowed"}, status_code=421)
        token = _bearer(request)
        try:
            row = await anyio.to_thread.run_sync(mcp_keys.lookup_key, token) if token else None
        except Exception:
            await anyio.to_thread.run_sync(registry.defer_close, token)
            return JSONResponse({"error": "close_pending"}, status_code=503)
        if row is None:
            return JSONResponse({"error": "invalid_key"}, status_code=401)
        closed = await anyio.to_thread.run_sync(registry.close_key, int(row["id"]))
        try:
            await anyio.to_thread.run_sync(mcp_keys.complete_closes, [mcp_keys.hash_key(token)], False)
        except Exception:
            await anyio.to_thread.run_sync(registry.defer_close, token)
            return JSONResponse({"error": "close_pending"}, status_code=503)
        return JSONResponse({"closed": closed})

    return Route(CLOSE_PATH, close, methods=["POST"])


def _session_id(ctx) -> str | None:
    request = getattr(ctx, "request", None)
    return request.headers.get("mcp-session-id") if request is not None else None


def _attempt_no(ctx) -> int | None:
    request = getattr(ctx, "request", None)
    return parse_attempt_no(request.headers.get(ATTEMPT_HEADER)) if request is not None else None


def _call_sync(registry: ContextRegistry, token: str, key_id: int, session_id, attempt_no, req: dict) -> dict:
    entry = registry.entry_for(token, key_id, session_id, attempt_no)
    with entry.lock:  # 1 つの文脈の呼び出しは 1 件ずつ
        return mcp_server.handle(req, entry.ctx)


def _call_tool_sync(entry, req: dict, waited: float, pool: ToolPool | None) -> dict:
    with entry.lock:
        if entry.closed:
            raise PermissionError("鍵は閉じられました")
        entry.ctx.queue_wait_sec = waited
        entry.ctx.run_tool_hook = pool.runner(entry.ctx) if pool is not None else None
        try:
            return mcp_server.handle(req, entry.ctx)
        except PoolFailure:
            return mcp_server._ok(req["id"], failed_result())


def _acquire_until(lock, until: float, stop) -> bool:
    """`until`（monotonic）まで錠を待つ。`stop` が真になったら待ちをやめる。取れたら True。"""
    while not stop():
        left = until - time.monotonic()
        if left <= 0:
            return False
        if lock.acquire(timeout=min(0.1, left)):
            return True
    return False


def _call_waiting_sync(registry: ContextRegistry, entry, req: dict) -> dict:
    """待つだけの道具（`limits.WAITING_TOOLS`）を、待ち行列の枠とプールを使わずに窓口のスレッドで動かす。
    守ること: 待ちの間は文脈の錠を持たない（文脈の状態は、錠の中の `handle` だけが書く）。鍵ごとに 1 件だけ動かす。
    """
    # ① 期限を決める ② 鍵ごとの錠を期限まで待つ（取れなければ混雑）③ 文脈の錠の外で道具の本体を動かす（鍵が閉じられたら待ちをやめる）
    # ④ 文脈の錠の中で、③ の結果を使って記録・切り詰めまで通す
    params = req["params"]
    started = (time.time(), time.monotonic())
    with mcp_context.use(entry.ctx):
        budget = mcp_server._tool_deadline_sec()
    deadline = started[1] + budget
    key_lock = registry.key_lock(entry.key_id)
    if not _acquire_until(key_lock, deadline - limits.min_run_sec(budget), lambda: entry.closed):
        return {"result": _busy_sync(entry, params)}
    try:
        if entry.closed:
            raise PermissionError("鍵は閉じられました")
        with mcp_context.use(entry.ctx):
            try:
                ahead = ("result", mcp_server.run_tool_ahead(params, deadline, lambda: entry.closed))
            except Exception as exc:
                ahead = ("raise", exc)
    finally:
        key_lock.release()

    def replay(*_args, **_kwargs):
        if ahead[0] == "raise":
            raise ahead[1]
        return ahead[1]
    with entry.lock:
        if entry.closed:
            raise PermissionError("鍵は閉じられました")
        entry.ctx.queue_wait_sec = 0.0
        entry.ctx.run_tool_hook = replay if ahead[1] is not None else None
        entry.ctx.call_started = started
        try:
            return mcp_server.handle(req, entry.ctx)
        finally:
            entry.ctx.call_started = None


def failed_result() -> dict:
    """プールの子が途中で終わって調べ終えなかったときの結果。やり直せる。"""
    body = {"error": limits.POOL_FAILED_ERROR, "notice": limits.POOL_FAILED_NOTICE}
    return {"content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}], "isError": True}


def busy_result() -> dict:
    """混雑の結果。道具は動かしていない。"""
    body = {"error": limits.BUSY_ERROR, "notice": limits.BUSY_NOTICE}
    return {"content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}], "isError": True}


def _busy_sync(entry, params: dict) -> dict:
    """道具を動かさずに混雑を返す。呼び出しの記録には error の 1 行を残す。"""
    with entry.lock, mcp_context.use(entry.ctx):
        if entry.closed:
            raise PermissionError("鍵は閉じられました")
        return mcp_server._record_tool_call(1, params, run=lambda rid, _p: mcp_server._ok(rid, busy_result()))["result"]


async def _dispatch(registry: ContextRegistry, gate: limits.FairGate, pool: ToolPool | None,
                    ctx, method: str, params: dict, waiting: anyio.CapacityLimiter | None = None) -> dict:
    """tools/call は、文脈ごとの順番 → 人ごとに順番をまわす待ち行列、の順に通す（どちらで待った時間も道具の期限に含める）。それ以外は待たせない。
    待つだけの道具（`limits.WAITING_TOOLS`）は順番も待ち行列も通さず `_call_waiting_sync` で動かす。
    守ること: 待ち行列の枠は、文脈の順番を取ってから取る。"""
    access = get_access_token()
    if access is None:
        raise PermissionError("鍵がありません")
    req = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    args = (registry, access.token, int(access.client_id), _session_id(ctx), _attempt_no(ctx))
    if method == "tools/call" and params.get("name") in limits.WAITING_TOOLS:
        entry = await anyio.to_thread.run_sync(registry.entry_for, *args[1:])
        waiting = waiting or anyio.CapacityLimiter(limits.WAITING_THREADS)
        if waiting.available_tokens < 1:
            return await anyio.to_thread.run_sync(_busy_sync, entry, params)
        resp = await anyio.to_thread.run_sync(_call_waiting_sync, registry, entry, req, limiter=waiting)
    elif method == "tools/call":
        # ① 文脈の順番を待つ（文脈が捨てられたら断る）② 残りの時間だけ待ち行列の枠を待つ ③ 枠の中で道具を動かす
        # 順番が来た時点・枠が取れた時点で残りが足りなければ、調べずに混雑を返す
        entry = await anyio.to_thread.run_sync(registry.entry_for, *args[1:])
        with mcp_context.use(entry.ctx):
            budget = mcp_server._tool_deadline_sec()
        started = time.monotonic()
        if not await entry.turn.acquire(lambda: entry.closed):
            raise PermissionError("鍵は閉じられました")
        try:
            left = budget - (time.monotonic() - started)
            external = params.get("name") in limits.EXTERNAL_SEARCH_TOOLS
            user = str(access.subject or access.client_id)
            if left < limits.min_run_sec(budget) or not await gate.acquire(user, left, external=external):
                return await anyio.to_thread.run_sync(_busy_sync, entry, params)
            try:
                waited = time.monotonic() - started
                if budget - waited < limits.min_run_sec(budget):
                    return await anyio.to_thread.run_sync(_busy_sync, entry, params)
                resp = await anyio.to_thread.run_sync(_call_tool_sync, entry, req, waited, pool)
            finally:
                gate.release(external=external)
        finally:
            entry.turn.release()
    else:
        resp = await anyio.to_thread.run_sync(_call_sync, *args, req)
    if "result" not in resp:
        raise RuntimeError((resp.get("error") or {}).get("message", "道具の呼び出しに失敗しました"))
    return resp["result"]


def create_app(port: int | None = None, *, max_inflight: int | None = None, pool_size: int | None = None,
               rg_max: int | None = None):
    """窓口の Starlette アプリ。起動と終了の処理で文脈の表・道具のプール・PG プール・Neo4j driver を閉じる。
    上限の引数を省くと環境変数（`limits`）から決める。`pool_size=0` はプールなし。
    """
    port = port or port_from_env()
    registry = ContextRegistry()
    size = limits.pool_size() if pool_size is None else pool_size
    gate = limits.FairGate(limits.gate_limit(max_inflight or limits.max_inflight(), size))
    waiting: list = []

    def waiting_limiter() -> anyio.CapacityLimiter:
        """待つだけの道具のスレッドの枠。イベントループの中で 1 回だけ作る。"""
        if not waiting:
            waiting.append(anyio.CapacityLimiter(limits.WAITING_THREADS))
        return waiting[0]
    rg_count = rg_max or limits.rg_max()
    pool = ToolPool(size, limits.pool_max_tasks(), rg_count) if size > 0 else None
    rg_slots = multiprocessing.get_context("spawn").Semaphore(rg_count) if pool is None else None

    async def on_list_tools(ctx, params):
        try:
            result = await _dispatch(registry, gate, pool, ctx, "tools/list", {})
        except path_rules.PathRulesUnavailable as e:
            raise RuntimeError(str(e)) from e
        return types.ListToolsResult.model_validate(result)

    async def on_call_tool(ctx, params):
        try:
            result = await _dispatch(registry, gate, pool, ctx, "tools/call",
                                     {"name": params.name, "arguments": params.arguments or {}},
                                     waiting_limiter())
        except path_rules.PathRulesUnavailable:
            return types.CallToolResult(content=[types.TextContent(
                type="text", text='{"error": "%s"}' % path_rules.UNAVAILABLE_ERROR_CODE)], is_error=True)
        return types.CallToolResult.model_validate(result)

    async def _sweeper():
        next_purge = time.monotonic()
        while True:
            await anyio.sleep(registry._sweep_interval)
            await anyio.to_thread.run_sync(registry.sweep)
            if time.monotonic() >= next_purge:
                next_purge = time.monotonic() + PURGE_INTERVAL_SEC
                await anyio.to_thread.run_sync(purge_stale_keys)

    @asynccontextmanager
    async def lifespan(_server):
        if rg_slots is not None:   # プールがあるときは、子のそれぞれに ToolPool が枠を渡す
            rg_search.configure_limit(rg_slots, limits.rg_threads(rg_count))
        async with anyio.create_task_group() as tg:
            tg.start_soon(_sweeper)
            try:
                yield {}
            finally:
                tg.cancel_scope.cancel()
                registry.clear()
                if pool is not None:
                    pool.shutdown()
                rg_search.configure_limit(None, 1)
                from .. import runtime_deps
                from ..store import db
                db.close_pg_pool()
                runtime_deps.close_neo4j_driver()

    server = Server(mcp_server.SERVER_INFO["name"], version=str(mcp_server.SERVER_INFO.get("version", "")),
                    lifespan=lifespan, on_list_tools=on_list_tools, on_call_tool=on_call_tool)
    app = server.streamable_http_app(
        transport_security=security_settings(port), host=HOST,
        auth=AuthSettings(issuer_url=f"http://{HOST}:{port}", resource_server_url=None,
                          validate_token_resource=False),
        token_verifier=KeyVerifier(registry))
    app.router.routes.append(_close_route(registry, port))
    app.state.registry = registry
    return app
