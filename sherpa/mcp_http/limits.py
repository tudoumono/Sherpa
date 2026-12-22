"""窓口の混み具合の上限（同時に通す呼び出しの数・プールの大きさ・rg の同時の本数）と、人ごとに順番をまわす待ち行列。
設計: docs/design/codex.md「MCP の道具」
"""
from __future__ import annotations

import os
from collections import deque

import anyio

MAX_INFLIGHT_ENV = "SHERPA_MCP_MAX_INFLIGHT"
POOL_SIZE_ENV = "SHERPA_MCP_POOL_SIZE"
POOL_MAX_TASKS_ENV = "SHERPA_MCP_POOL_MAX_TASKS"
RG_MAX_ENV = "SHERPA_MCP_RG_MAX"
DEFAULT_MAX_INFLIGHT = 8
DEFAULT_POOL_SIZE = 8
DEFAULT_POOL_MAX_TASKS = 200
DEFAULT_RG_MAX = 3

BUSY_ERROR = "tool_busy"
BUSY_NOTICE = ("検索の窓口が混んでいて、この呼び出しでは何も調べていません。"
               "この結果を「該当なし」「見つからない」の根拠にしないでください。少し待って同じ呼び出しをもう一度試してください。")


POOL_FAILED_ERROR = "tool_pool_failed"
POOL_FAILED_NOTICE = ("道具のプロセスが途中で終わったため、この呼び出しでは調べ終えていません。"
                      "この結果を「該当なし」「見つからない」の根拠にしないでください。同じ呼び出しをもう一度試してください。")

# 待つだけの道具。待ち行列の枠とプールを使わず窓口のスレッドで動かし、鍵ごとに 1 件だけにする（`server._call_waiting_sync`）
WAITING_TOOLS = frozenset({"pdf_page_ocr"})
EXTERNAL_SEARCH_TOOLS = frozenset({"es_search", "graph_neighbors", "graph_resolve", "graph_impact"})
WAITING_THREADS = 32   # 待つだけの道具が同時に使う窓口のスレッドの上限（超えたら混雑）

MIN_RUN_SEC = 2.0   # 枠が取れた時点の残りがこれ未満なら、道具を動かさず混雑にする（期限が短い設定ではその 10 分の 1）
TURN_STOP_POLL_SEC = 0.1   # 文脈の順番を待つ呼び出しが、文脈が捨てられたかを見に行く間隔


def min_run_sec(budget: float) -> float:
    return min(MIN_RUN_SEC, budget / 10)


def int_env(name: str, default: int, *, minimum: int = 1) -> int:
    """整数の環境変数。未設定・数値でない・`minimum` 未満は既定。"""
    try:
        v = int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default
    return v if v >= minimum else default


def max_inflight() -> int:
    return int_env(MAX_INFLIGHT_ENV, DEFAULT_MAX_INFLIGHT)


def gate_limit(inflight: int, pool: int) -> int:
    """待ち行列の実際の上限。プールがあるときは子の数を超えない（設定の `SHERPA_MCP_MAX_INFLIGHT` はそのまま）。"""
    return min(inflight, pool) if pool > 0 else inflight


def pool_size() -> int:
    """プールの子の数。0 はプールなし（窓口のプロセスの中で動かす）。"""
    return int_env(POOL_SIZE_ENV, DEFAULT_POOL_SIZE, minimum=0)


def pool_max_tasks() -> int:
    return int_env(POOL_MAX_TASKS_ENV, DEFAULT_POOL_MAX_TASKS)


def rg_max() -> int:
    return int_env(RG_MAX_ENV, DEFAULT_RG_MAX)


def rg_threads(slots: int) -> int:
    """rg 1 本の `-j`。使えるコア数 ÷ 同時の本数（1 以上）。"""
    try:
        cores = len(os.sched_getaffinity(0))
    except AttributeError:
        cores = os.cpu_count() or 1
    return max(1, cores // max(1, slots))


class _Waiter:
    def __init__(self, external=False):
        self.external = external
        self.event = anyio.Event()
        self.granted = False


class FairGate:
    """同時の数の上限つきの待ち行列。空いた枠は、待っている人を 1 人ずつ順にまわして渡す（1 人が全部の枠を占めない）。1 つのイベントループの中だけで使う。"""

    def __init__(self, limit: int):
        self.limit = limit
        self.running = 0
        self._external_running = 0
        self._external_limit = max(1, limit - 1)
        self._queues: dict[str, deque[_Waiter]] = {}
        self._ring: deque[str] = deque()

    async def acquire(self, user: str, timeout: float, *, external: bool = False) -> bool:
        """枠を取れたら True。`timeout` 秒待っても取れなければ待ちをやめて False。"""
        waiter = _Waiter(external)
        if user not in self._queues:
            self._queues[user] = deque()
            self._ring.append(user)
        self._queues[user].append(waiter)
        self._grant()
        if waiter.granted:
            return True
        try:
            with anyio.move_on_after(max(timeout, 0.0)):
                await waiter.event.wait()
        except BaseException:
            self._abandon(user, waiter)
            raise
        if waiter.granted:
            return True
        self._abandon(user, waiter)
        return False

    def release(self, *, external: bool = False) -> None:
        self.running -= 1
        self._external_running -= int(external)
        self._grant()

    def _abandon(self, user: str, waiter: _Waiter) -> None:
        if waiter.granted:
            self.release(external=waiter.external)
            return
        queue = self._queues.get(user)
        if queue is not None and waiter in queue:
            queue.remove(waiter)
            if not queue:
                del self._queues[user]
                self._ring.remove(user)

    def _grant(self) -> None:
        while self.running < self.limit and self._ring:
            # 外部検索が上限でも、別の文脈の原本読取には残りの枠を渡す。
            for user in self._ring:
                waiter = next((w for w in self._queues[user]
                               if not w.external or self._external_running < self._external_limit), None)
                if waiter is not None:
                    break
            else:
                return
            self._ring.remove(user)
            self._queues[user].remove(waiter)
            if self._queues[user]:
                self._ring.append(user)
            else:
                del self._queues[user]
            waiter.granted = True
            self.running += 1
            self._external_running += int(waiter.external)
            waiter.event.set()


class TurnLine:
    """1 つの文脈の順番。来た順に 1 件ずつ通す。1 つのイベントループの中だけで使う。"""

    def __init__(self):
        self.held = False
        self._waiters: deque[_Waiter] = deque()

    async def acquire(self, stop) -> bool:
        """順番が来たら True。`stop` が真になったら待ちをやめて False。期限では切らない（待った時間は呼ぶ側が数える）。"""
        if not self.held:
            self.held = True
            return True
        waiter = _Waiter()
        self._waiters.append(waiter)
        try:
            while not waiter.granted and not stop():
                with anyio.move_on_after(TURN_STOP_POLL_SEC):
                    await waiter.event.wait()
        except BaseException:
            self._leave(waiter)
            raise
        if waiter.granted and not stop():
            return True
        self._leave(waiter)
        return False

    def release(self) -> None:
        """順番を次の 1 件へ渡す。待っている呼び出しが無ければ空ける。"""
        if self._waiters:
            waiter = self._waiters.popleft()
            waiter.granted = True
            waiter.event.set()
        else:
            self.held = False

    def _leave(self, waiter: _Waiter) -> None:
        if waiter.granted:
            self.release()
        else:
            self._waiters.remove(waiter)
