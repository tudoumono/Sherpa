"""道具の本体（`tool_dispatch.run_tool` から先の重い処理）を動かすプロセスのプール。
子へ渡すのは文脈の設定（環境変数の dict）・道具の名前と引数・文脈の続きの状態だけ（取り込みの後の走査の結果は一覧の道具のときだけ渡して戻す）。質問カードの回数・呼び出しの記録・切り詰めは窓口の親に残る。
設計: docs/design/codex.md「MCP の道具」
"""
from __future__ import annotations

import concurrent.futures
import multiprocessing
import multiprocessing.connection
import os
import threading
import time
from collections import OrderedDict
from concurrent.futures.process import BrokenProcessPool

from .. import grep_tool, mcp_context, rg_search, scope_infer
from ..parts.read import listing
from .limits import POOL_FAILED_ERROR, rg_threads

RESULT_GRACE_SEC = 5.0   # 子が自分の期限で止まるのを、親が余分に待つ秒数
CHILD_RECHECK_SEC = 0.2  # 子が足りないと見えたとき、入れ替えの途中かを見分けるためにもう一度数えるまでの秒数


def _init_child(rg_slots, threads: int) -> None:
    from .. import mcp_server, tool_dispatch  # noqa: F401  最初の呼び出しの前に読み込んでおく
    rg_search.configure_limit(rg_slots, threads)
    parent = multiprocessing.parent_process()
    if parent is not None:   # 守ること: 親が突然終わっても子を残さない
        threading.Thread(target=_exit_with_parent, args=(parent.sentinel,), daemon=True).start()


def _exit_with_parent(sentinel) -> None:
    """親のプロセスが消えるまで待ち、消えたら子を終える（後片付けをせず、走っている道具も止める）。"""
    multiprocessing.connection.wait([sentinel])
    os._exit(1)


def _child_run(env: dict, state: dict, name: str, args: dict, world: str, scope, kwargs: dict, deadline: float) -> dict:
    """子の中で道具を 1 回動かす。`deadline` は親が決めた絶対の期限（time.monotonic）で、過ぎていれば動かさない。
    期限・旧世代グラフ・除外の規則の読めない失敗は印を付けて返し、親が元の例外に戻す。"""
    from .. import path_rules, tool_dispatch
    from ..ingest.world_neo4j import GraphSchemaEraError
    ctx = mcp_context.McpContext(env)
    ctx.page_tokens = OrderedDict(state["page_tokens"])
    ctx.after_ingest_walks = dict(state["after_ingest_walks"])
    if time.monotonic() >= deadline:
        return {"exc": "deadline"}
    with mcp_context.use(ctx):
        try:
            result = tool_dispatch.run_tool(name, args, world, scope, deadline=deadline, **kwargs)[0]
        except (grep_tool.GrepDeadlineExceeded, scope_infer.ScopeWalkDeadlineExceeded):
            return {"exc": "deadline"}
        except GraphSchemaEraError as e:
            return {"exc": "schema_era", "world": e.world, "stored_era": e.stored_era}
        except path_rules.PathRulesUnavailable as e:
            return {"exc": "path_rules", "message": str(e)}
    return {"result": result, "page_tokens": list(ctx.page_tokens.items()), "read_version": ctx.read_version,
            "after_ingest_walks": ctx.after_ingest_walks, "hit_scores": ctx.hit_scores, "hit_ranks": ctx.hit_ranks}


class PoolFailure(RuntimeError):
    """プールの子が途中で終わるなどで、道具を動かせなかった。同じ呼び出しはやり直せる。"""

    error_code = POOL_FAILED_ERROR  # 呼び出しの記録の `exception_code`


class ToolPool:
    """spawn 方式の子のプール。子は `max_tasks` 回で入れ替える。"""

    def __init__(self, size: int, max_tasks: int, rg_slot_count: int, child=_child_run):
        self._size = size
        self._max_tasks = max_tasks
        self._rg_count = rg_slot_count
        self._threads = rg_threads(rg_slot_count)
        self._child = child
        self._ctx = multiprocessing.get_context("spawn")
        self._lock = threading.Lock()
        self._executor: concurrent.futures.ProcessPoolExecutor | None = None
        self._closed = False

    def _get(self) -> concurrent.futures.ProcessPoolExecutor:
        with self._lock:
            if self._closed:
                raise RuntimeError("道具のプールは閉じています")
            if self._executor is None:
                # 子を作り直すたびに rg の枠も作り直す（落ちた子が持っていた枠を引き継がない）
                self._executor = concurrent.futures.ProcessPoolExecutor(
                    self._size, mp_context=self._ctx, initializer=_init_child,
                    initargs=(self._ctx.Semaphore(self._rg_count), self._threads), max_tasks_per_child=self._max_tasks)
            return self._executor

    def _discard(self, executor) -> None:
        """壊れた executor を外す。守ること: 止めるのは外したスレッドだけ（同じ executor を 2 度止めない）。"""
        with self._lock:
            if self._executor is not executor:
                return
            self._executor = None
        self._stop(executor)

    @staticmethod
    def _stop(executor) -> None:
        procs = list((getattr(executor, "_processes", None) or {}).values())
        if not any(p.is_alive() for p in procs) and getattr(executor, "_pending_work_items", None):
            # 守ること: 子が 1 つも無いまま渡し待ちを残すと executor の管理スレッドが終わらず、プロセスの終了が止まる。
            # 子を起こせなくても、止める処理（shutdown・terminate/kill）は必ず最後まで行う
            try:
                with executor._shutdown_lock:
                    if (isinstance(executor._processes, dict) and not executor._broken
                            and not executor._shutdown_thread):
                        executor._spawn_process()
                        procs = list(executor._processes.values())
            except Exception:
                pass
        executor.shutdown(wait=False, cancel_futures=True)
        for p in procs:
            if p.is_alive():
                p.terminate()
        for p in procs:
            p.join(3)
            if p.is_alive():
                p.kill()
                p.join(3)

    def _short_of_children(self, executor) -> bool:
        """子の補充が止まっている（生きている子が 0、または渡し待ちとプールの数の小さい方より少ない状態が、短い待ちの後も続く）。
        守ること: 上限の回数で抜けた子の代わりを作らない Python の版（3.12）でも、子の無いプールを使い続けない。
        子は呼び出しに応じて作られ、入れ替えの間も一時的に減るので、プールの数との比べだけで作り直さない。"""
        for wait in (0.0, CHILD_RECHECK_SEC):
            time.sleep(wait)
            alive = sum(p.is_alive() for p in list((getattr(executor, "_processes", None) or {}).values()))
            pending = len(getattr(executor, "_pending_work_items", None) or {})
            if alive and alive >= min(pending, self._size):
                return False
        return True

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            executor, self._executor = self._executor, None
        if executor is not None:
            self._stop(executor)

    def runner(self, ctx: mcp_context.McpContext):
        """`ctx.run_tool_hook` に差す関数。`tool_dispatch.run_tool` と同じ引数・同じ戻り値の形で、子で動かす。"""

        def run(name, args, world, scope_paths, deadline=None, **kwargs):
            deadline = deadline if deadline is not None else time.monotonic()
            walks = name in listing.AFTER_INGEST_TOOLS
            state = {"page_tokens": list(ctx.page_tokens.items()), "after_ingest_walks": ctx.after_ingest_walks if walks else {}}
            for attempt in (0, 1):   # 空いている子が死んでいたときは、作り直したプールで 1 回だけ出し直す
                executor = self._get()
                try:
                    future = executor.submit(self._child, dict(ctx.environ), state, name, args, world,
                                             scope_paths, kwargs, deadline)
                    break
                except RuntimeError as e:   # BrokenProcessPool・閉じた後の submit
                    self._discard(executor)
                    if attempt:
                        raise PoolFailure("道具のプロセスを起こせませんでした") from e
            try:
                out = future.result(timeout=max(deadline - time.monotonic(), 0.0) + RESULT_GRACE_SEC)
            except concurrent.futures.TimeoutError as e:
                # まだ始まっていなければ子で走らせない（始まっていれば子が自分で絶対の期限を見て止まる）。
                # 子へ渡せていない・子が足りないときは、次の呼び出しを作り直したプールで動かす
                if future.cancel() or self._short_of_children(executor):
                    self._discard(executor)
                raise grep_tool.GrepDeadlineExceeded() from e
            except BrokenProcessPool as e:
                self._discard(executor)
                raise PoolFailure("道具のプロセスが途中で終わりました") from e
            exc = out.get("exc")
            if exc == "deadline":
                raise grep_tool.GrepDeadlineExceeded()
            if exc == "schema_era":
                from ..ingest.world_neo4j import GraphSchemaEraError
                raise GraphSchemaEraError(out["world"], out["stored_era"])
            if exc == "path_rules":
                from .. import path_rules
                raise path_rules.PathRulesUnavailable(out["message"])
            ctx.page_tokens = OrderedDict(out["page_tokens"])
            if walks:
                ctx.after_ingest_walks = out["after_ingest_walks"]
            ctx.hit_scores, ctx.hit_ranks = out["hit_scores"], out["hit_ranks"]
            ctx.read_version = out.get("read_version")
            return out["result"], set(), [], []

        return run
