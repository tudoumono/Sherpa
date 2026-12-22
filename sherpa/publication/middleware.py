"""利用者向けの検索とダウンロードは応答の送信終了まで公開先を保持する。"""
from contextlib import ExitStack

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from . import binding, sources, state

_PATHS = ("/ext/v1/folders", "/ext/v1/changes", "/ext/v1/search", "/ext/v1/doc", "/ext/v1/capabilities", "/documents",
          "/scopes", "/admin/es/search", "/ingest/preview", "/chat/tools-availability")


def _acquire(stack):
    from sherpa import store
    from .storage import check_schema

    with store._connect() as c:
        if not c.execute("SELECT to_regclass('public.search_publications') AS t").fetchone()["t"]:
            return None
        rows = c.execute("SELECT world,state FROM public.search_publications LIMIT 2").fetchall()
    if not rows:
        registered = [row for row in store.list_worlds_db() if row.get("last_sig")]
        if not registered:
            return None
        if len(registered) != 1:
            raise HTTPException(409, "登録フォルダの公開状態を確認してください。")
        world = registered[0]["world_id"]
        rows = [{"world": world, "state": state.ensure(world)}]
    if len(rows) > 1:
        raise HTTPException(409, "登録フォルダの公開状態を確認してください。")
    world, record = rows[0]["world"], rows[0]["state"]["live"]
    stack.enter_context(binding._lock(world, record["slot"], write=False))
    if state.read(world)["live"]["id"] != record["id"]:
        raise HTTPException(409, "検索データが切り替わりました。もう一度お試しください。")
    if record["slot"] == "B":
        check_schema(world)
    return world, record


class PublicationMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith(_PATHS):
            return await self.app(scope, receive, send)
        stack = ExitStack()
        try:
            try:
                target = await run_in_threadpool(_acquire, stack)
            except Exception as exc:
                if scope["path"] in {"/documents/download", "/documents", "/scopes"} and scope.get("method") == "GET":
                    from starlette.requests import Request
                    from sherpa.deps import _DEFAULT_WORLD

                    world = Request(scope).query_params.get("world") or _DEFAULT_WORLD
                    with sources.originals_only(world):
                        return await self.app(scope, receive, send)
                code = exc.status_code if isinstance(exc, HTTPException) else 503
                return await JSONResponse({"detail": "検索データの公開状態を確認できません。"}, code)(scope, receive, send)
            if not target:
                return await self.app(scope, receive, send)
            world, record = target
            with binding.select(world, record), sources.checking(world):
                return await self.app(scope, receive, send)
        finally:
            await run_in_threadpool(stack.close)
