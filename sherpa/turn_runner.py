"""回答の実行の側（このプロセスが起こしたターンのスレッドの取っ手・止める合図・書けなかった後始末の積み直し・止める依頼の見張り・通常の停止）。
設計: docs/design/chat.md「停止と同時実行」

- プロセスの中に持つのは、自分が起こしたスレッドの取っ手・止める合図・実行の記録（`_LOCAL`）と、書けなかった後始末（`_PENDING`）だけ。
  後始末（終わりの状態・予約の取り消し・外部ジョブの枠を返す）は `must_write` で書き、失敗したら見張りが DB の戻りを待って書き直す。
- 止める依頼は、プロセスに 1 つの見張りが行から読み、自分の実行の `threading.Event` を立てる。
- ターンのスレッドは自分のターンに結び付く（`chat_runs.bind_turn`）。会話への保存は、そのターンがまだ自分の実行中のときだけ通る（ほかのプロセスが中断にした後は書かない）。
- 守ること: `fastapi`・`starlette` を import しない。
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

from . import memtrim, stop_kind
from .chat_run_journal import RunJournal
from .store import chat_events, chat_runs

_log = logging.getLogger("sherpa")

# 通常の停止で、実行中のチャットの終了を待つ時間（秒）。
SHUTDOWN_WAIT_SECONDS = 10.0
# 見張りが止める依頼を読む間隔（秒）。
STOP_WATCH_SECONDS = 0.5


class StopEvent(threading.Event):
    """ターンの止める合図。`by_shutdown` は通常の停止（`shutdown_turns`）で立てたときだけ真。"""
    by_shutdown = False


@dataclass
class _LocalRun:
    stop_event: threading.Event
    journal: RunJournal
    thread: threading.Thread | None = field(default=None)
    owner: str | None = None


_LOCAL: dict[str, _LocalRun] = {}
_LOCAL_LOCK = threading.Lock()
_PENDING: list[tuple[str, Callable[[], None]]] = []
_WATCH_WAKE = threading.Event()
_watcher: threading.Thread | None = None


def must_write(fn: Callable[[], None], what: str) -> None:
    """必ず届かせる書き込み。失敗したら手元に積み、見張りが DB の戻りを待って書き直す（例外は外へ出さない）。
    守ること: `fn` は何度呼んでも同じ結果になる書き込みに限る。
    """
    try:
        fn()
        return
    except Exception as e:
        _log.warning("%sを書けませんでした（DB が戻ったら書き直します）: %s: %s", what, type(e).__name__, e)
    with _LOCAL_LOCK:
        _PENDING.append((what, fn))
    _ensure_watcher()


def _rewrite_pending() -> None:
    """積んだ書き込みを 1 回ずつ試し、失敗したものを積み直す。"""
    with _LOCAL_LOCK:
        todo = list(_PENDING)
        _PENDING.clear()
    failed = []
    for what, fn in todo:
        try:
            fn()
        except Exception:
            failed.append((what, fn))
    if failed:
        with _LOCAL_LOCK:
            _PENDING[:0] = failed


def flush_pending() -> None:
    """積んだ書き込みを 1 回試す（止まる前に呼ぶ・残りは起動時の回収に任せる）。"""
    _rewrite_pending()


def _forget(turn_id: str) -> None:
    with _LOCAL_LOCK:
        _LOCAL.pop(turn_id, None)


def _event_writer(turn_id: str) -> Callable[[dict], None]:
    """出来事を表へ足す関数。書き込みの失敗は回答を止めない（ログだけ）。"""
    failures = [0]

    def _append(payload: dict) -> None:
        try:
            chat_events.append(turn_id, payload)
        except Exception as e:
            failures[0] += 1
            if failures[0] <= 3:
                _log.warning("チャットの出来事を保存できませんでした（回答は続けます）: turn_id=%s %s: %s",
                             turn_id, type(e).__name__, e)
    return _append


def launch(*, turn_id: str, uid: str, conversation_id: int, started_at: datetime,
           run_fn: Callable[[threading.Event, Callable[[dict], None]], None],
           owner: str | None = None, stop_requested: bool = False) -> _LocalRun:
    """取り出したターンの実処理を background thread で起動する。スレッドの起動に失敗したら行を失敗で終えて re-raise する。
    `owner` は取り出したワーカーの名前（`shutdown_turns` の対象を絞る）。`stop_requested` なら止める合図を立てた状態で始める。
    """
    journal = RunJournal(turn_id=turn_id, conversation_id=conversation_id, user_id=uid, started_at=started_at)
    stop_event = StopEvent()
    if stop_requested:
        stop_event.set()
    local = _LocalRun(stop_event=stop_event, journal=journal, owner=owner)
    emit = journal.wrap(_event_writer(turn_id))

    def _run():
        status, reason = "completed", None
        chat_runs.bind_turn(turn_id, owner)
        try:
            run_fn(stop_event, emit)
        except chat_runs.TurnNotOwned as e:
            _log.warning("ほかのプロセスが終わらせたターンの保存をやめました: turn_id=%s %s", turn_id, e)
            status, reason = "failed", type(e).__name__
        except Exception as e:
            # 未捕捉の例外でも枠を占有したまま残さない。DB への永続は呼び出し側（run_fn）の責務で、ここは出来事にエラーを積んで枠を解放するだけ。
            _log.exception("chat turn crashed: turn_id=%s uid=%s", turn_id, uid)
            message = {"timeout": "回答の作成がタイムアウトしました。もう一度お試しください。",
                       "transport_error": "AI との通信に失敗しました。時間をおいてもう一度お試しください。"
                       }.get(stop_kind.from_exception(e), "内部エラーが発生しました。もう一度お試しください。")
            emit({"type": "error", "message": message})
            status, reason = "failed", type(e).__name__
        finally:
            chat_runs.bind_turn(None)
            if status == "completed" and stop_event.is_set():
                status = "stopped"
            must_write(lambda: _finish(journal, status, reason), "チャットの終わりの状態")
            _forget(turn_id)
            memtrim.release()   # 1 ターンで積んだ分のメモリを OS へ返す（Linux のみ・30 秒に 1 回まで）

    with _LOCAL_LOCK:
        _LOCAL[turn_id] = local
    try:
        local.thread = threading.Thread(target=_run, daemon=True, name=f"sherpa-turn-{turn_id[:8]}")
        local.thread.start()
    except Exception as e:
        _forget(turn_id)
        reason = type(e).__name__
        must_write(lambda: _finish(journal, "failed", reason), "チャットの終わりの状態")
        raise
    if stop_requested:
        must_write(lambda: chat_runs.mark_stop_seen([turn_id]), "止める依頼が届いた印")
    _ensure_watcher()
    return local


def _finish(journal: RunJournal, status: str, reason: str | None) -> None:
    if not journal.finish(status, reason):
        raise RuntimeError("終わりの状態を書けませんでした")


def _ensure_watcher() -> None:
    """止める依頼の見張り（プロセスに 1 本）を起こし、待っていれば起こす。"""
    global _watcher
    with _LOCAL_LOCK:
        if _watcher is None or not _watcher.is_alive():
            _watcher = threading.Thread(target=_watch_loop, daemon=True, name="sherpa-turn-stop-watch")
            _watcher.start()
    _WATCH_WAKE.set()


def _watch_loop() -> None:
    """① 積んだ書き込みを書き直す ② 自分が実行中のターンのうち止める依頼が付いたものの合図を立てる。
    実行中のターンも積んだ書き込みも無い間は DB を読まない。
    """
    failures = 0
    while True:
        with _LOCAL_LOCK:
            watching = {tid: r.stop_event for tid, r in _LOCAL.items() if not r.stop_event.is_set()}
            pending = bool(_PENDING)
        if not watching and not pending:
            _WATCH_WAKE.wait()
            _WATCH_WAKE.clear()
            continue
        if pending:
            _rewrite_pending()
        if not watching:
            time.sleep(STOP_WATCH_SECONDS)
            continue
        try:
            hits = chat_runs.stop_requested(list(watching))
            for tid in hits:
                watching[tid].set()
            chat_runs.mark_stop_seen(hits)   # 合図を立ててから書く
            failures = 0
        except Exception as e:
            failures += 1
            if failures <= 3:
                _log.warning("チャットの停止の依頼を読めませんでした: %s: %s", type(e).__name__, e)
        time.sleep(STOP_WATCH_SECONDS)


def shutdown_turns(wait_seconds: float | None = None, *, owner: str | None = None) -> list[str]:
    """通常の停止で呼ぶ。このプロセスが実行中のチャット（`owner` を渡すとそのワーカーが取り出した分だけ）に停止を求め、`wait_seconds` まで待つ。
    終わらなかったターンは、途中経過を保存して「中断」として記録し（会話に注記を残す）、その turn_id を返す。呼び出しの後に DB を閉じてよい。
    """
    from . import chat_run_journal
    deadline = time.monotonic() + (SHUTDOWN_WAIT_SECONDS if wait_seconds is None else wait_seconds)
    with _LOCAL_LOCK:
        running = [(tid, r) for tid, r in _LOCAL.items() if owner is None or r.owner == owner]
    for _, r in running:
        if not r.stop_event.is_set():   # 利用者が先に止めた回答は、利用者の停止のまま
            r.stop_event.by_shutdown = True
        r.stop_event.set()
    for _, r in running:
        if r.thread is not None:
            r.thread.join(timeout=max(0.0, deadline - time.monotonic()))
    interrupted: list[str] = []
    for turn_id, r in running:
        if r.thread is not None and not r.thread.is_alive():
            continue
        try:
            progress = r.journal.snapshot()   # 手元の途中経過を、中断の状態と同じ書き込みで残す
            run = chat_runs.get_run(turn_id)
            if run is not None and run["status"] == "running" \
                    and chat_run_journal.interrupt_run(run, "shutdown", progress=progress):
                interrupted.append(turn_id)
        except Exception as e:
            _log.warning("停止時のチャットの中断記録に失敗しました: turn_id=%s %s: %s",
                         turn_id, type(e).__name__, e)
    _rewrite_pending()   # 積んだ書き込みは止まる前に 1 回試す（残りは起動時の回収に任せる）
    return interrupted
