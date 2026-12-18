"""チャットターンの実行記録（プロセスが消えても、どこまで進んだかが残るようにする）。
設計: docs/design/chat.md「停止と同時実行」

- `RunJournal`: 1 ターン分。調査の記録（node イベント）を id ごとの最新で、回答の途中の本文（`answer_partial` イベント）を最新の 1 件で持ち、一定間隔で DB（`store.chat_runs`）へ小分けに保存し、終わったら終わりの状態を書く。
  `answer_partial` は記録だけが受け取り、画面へは流さない。行は受付（`chat_turns.start_turn` の予約）が作り、ここは途中経過と終わりの状態だけを書く。
- `recover_unfinished`: 持ち主のワーカーが死んで「実行中」のまま残った記録・取り出されないまま残った依頼を中断にし、会話に途中までの記録・回答の途中の本文・注記を残す。
  古い予約を消す。持ち主の居ない外部ジョブの回収（`store.codex_jobs.recover_orphaned`）も同じ回で呼ぶ。
  API の起動時と、回答のワーカーの起動時と、API と回答のワーカーの周期（`recover_loop`）で呼ぶ（同時に呼ばれても 1 つだけが走る）。
- `interrupt_run`: 実行中のターンを中断として記録する（起動時の回収と、停止時に終わらなかったターンの両方）。
- 保存の失敗は回答を止めない。記録の `save_failures` に回数を残し、ログに出す。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Callable

from .store import chat_runs
from .store import codex_jobs as store_jobs

_log = logging.getLogger("sherpa")

# 途中経過を保存する間隔（秒）。イベントが届いたときに、前回の保存から経っていれば保存する（タイマーのスレッドは持たない）。
FLUSH_INTERVAL_SECONDS = 3.0
# 1 ターンに保存する調査の記録と回答の途中の本文の合計の上限（JSON のバイト数）。超えたら調査の記録を古い順に落とし、落とした数を記録に残す。
# 回答の途中の本文はこのうち `MAX_PARTIAL_BYTES` までで、超えた分は末尾を切る。
MAX_PROGRESS_BYTES = 2_000_000
MAX_PARTIAL_BYTES = 500_000

INTERRUPTED_NOTICE = "Slouch が途中で止まったため、ここまでの回答です。"
_DROPPED_NOTICE = "調査の記録が長いため、古い分を省いています。"


class RunJournal:
    """1 ターンの実行記録。`observe` は実行スレッドから、停止処理の `flush` は別スレッドから呼ばれ得るため、記録の中身は `_lock` で守る。"""

    def __init__(self, *, turn_id: str, conversation_id: int, user_id: str,
                 started_at: datetime | None = None):
        self.turn_id = turn_id
        self.conversation_id = conversation_id
        self.user_id = user_id
        self.started_at = started_at or datetime.now(timezone.utc)
        self._nodes: dict[str, dict] = {}
        self._sizes: dict[str, int] = {}
        self._bytes = 0
        self._partial = ""
        self._partial_bytes = 0
        self.events_dropped = 0
        self.save_failures = 0
        self._dirty = False
        self._last_flush = time.monotonic()
        self._lock = threading.Lock()

    def wrap(self, emit: Callable[[dict], None]) -> Callable[[dict], None]:
        """イベントを記録してから `emit` へ渡す関数を返す。"""
        def _emit(payload: dict) -> None:
            self.observe(payload)
            if payload.get("type") != "answer_partial":
                emit(payload)
        return _emit

    def observe(self, payload: dict) -> None:
        if payload.get("type") == "answer_partial" and isinstance(payload.get("text"), str):
            with self._lock:
                self._put_partial(payload["text"])
            self._touch()
        elif payload.get("type") == "node" and payload.get("id"):
            with self._lock:
                self._put(str(payload["id"]), payload)
            self._touch()

    def _touch(self) -> None:
        self._dirty = True
        if time.monotonic() - self._last_flush >= FLUSH_INTERVAL_SECONDS:
            self.flush()

    def _put_partial(self, text: str) -> None:
        raw = text.encode("utf-8")[:MAX_PARTIAL_BYTES]
        self._partial = raw.decode("utf-8", errors="ignore")
        self._partial_bytes = len(self._partial.encode("utf-8"))
        self._trim_nodes()

    def _put(self, node_id: str, payload: dict) -> None:
        size = len(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))
        self._bytes += size - self._sizes.get(node_id, 0)
        self._sizes[node_id] = size
        self._nodes[node_id] = payload
        self._trim_nodes()

    def _trim_nodes(self) -> None:
        while self._bytes + self._partial_bytes > MAX_PROGRESS_BYTES and len(self._nodes) > 1:
            oldest = next(iter(self._nodes))
            self._nodes.pop(oldest)
            self._bytes -= self._sizes.pop(oldest, 0)
            self.events_dropped += 1

    def flush(self) -> None:
        self._last_flush = time.monotonic()
        if self._safe(self._save):
            self._dirty = False

    def snapshot(self) -> dict:
        """今の途中経過（調査の記録と回答の途中の本文）。"""
        with self._lock:
            nodes = list(self._nodes.values())
            partial = self._partial
        return {"nodes": nodes, **({"partial_text": partial} if partial else {})}

    def _save(self) -> None:
        snap = self.snapshot()
        chat_runs.save_progress(
            turn_id=self.turn_id, nodes=snap["nodes"],
            events_dropped=self.events_dropped, save_failures=self.save_failures,
            partial_text=snap.get("partial_text", ""))

    def finish(self, status: str, reason: str | None = None) -> bool:
        """終わりの状態を書く。完了は途中経過を消す（回答と記録は会話に保存済み）。書き込みが失敗したら False。
        守ること: 完了以外（失敗・停止）は、途中の本文と調査の記録を終わりの状態と同じ書き込みで保存する（直前の小分けの保存からの分を失わない）。
        """
        progress = self.snapshot() if status != "completed" else None
        return self._safe(lambda: chat_runs.finish_run(
            turn_id=self.turn_id, status=status, reason=reason,
            keep_progress=(status != "completed"), events_dropped=self.events_dropped,
            save_failures=self.save_failures, progress=progress))

    def _safe(self, fn) -> bool:
        try:
            fn()
            return True
        except Exception as e:
            self.save_failures += 1
            if self.save_failures <= 3:
                _log.warning("チャット実行の記録を保存できませんでした（回答は続けます）: turn_id=%s %s: %s",
                             self.turn_id, type(e).__name__, e)
            return False


def interrupt_run(run: dict, reason: str, progress: dict | None = None) -> bool:
    """実行中の記録 1 件を中断にし、会話に途中までの記録と注記を残す。実際に中断にしたら True。
    会話に、この実行の開始以降の assistant の回答が既にあれば（回答の保存後・終了の記録前に止まった）、注記は足さず状態だけを直す。
    `progress`（まだ動いているプロセスの手元の途中経過）を渡すと、DB の途中経過の代わりにそれを会話に残し、中断の状態と同じ書き込みで記録にも残す。
    会話に結び付く前の予約は行を消す。会話を消されたターンは、会話に何も残さず状態だけを中断にする（行は掃除が消す）。
    """
    if progress is not None:
        run = {**run, "progress": progress}
    turn_id = run["turn_id"]
    cid = run["conversation_id"]
    if run.get("conversation_ref") is None and cid is None:
        return chat_runs.drop_reservation(turn_id)
    if cid is None:
        return chat_runs.mark_interrupted(turn_id, reason)
    msg_id = None
    if not chat_runs.has_assistant_message_since(cid, run["started_at"]):
        msg_id = _save_interrupted_message(run)
    changed = chat_runs.mark_interrupted(turn_id, reason, progress=progress)
    if changed and msg_id is not None:
        _audit_interrupted(run, msg_id)
    return changed


def _save_interrupted_message(run: dict) -> int | None:
    from . import answer_shape, store
    from .chat_trace_cap import _cap_trace_v2
    cid = run["conversation_id"]
    progress = run.get("progress") or {}
    nodes = {n["id"]: n for n in (progress.get("nodes") or []) if isinstance(n, dict) and n.get("id")}
    env = {"lens": "chat", "headline": str(progress.get("partial_text") or ""), "summary": {"total": 0}, "data": {}, "sources": [],
           "completion": "partial", "trace_version": 2}
    answer_shape.seal(env)
    answer_shape.add_notice(env, "recovered_error", INTERRUPTED_NOTICE)
    if run.get("events_dropped"):
        answer_shape.add_notice(env, "recovered_error", _DROPPED_NOTICE)
    try:
        personal = bool(store.conversation_is_personal_tainted(cid))
    except Exception:
        personal = True   # 判定できなければ個人扱いへ倒す
    msg = store.add_message(cid, "assistant", env["headline"], lens="chat", answer=env,
                            trace=_cap_trace_v2(nodes) if nodes else None, personal=personal)
    return msg["id"]


def _audit_interrupted(run: dict, assistant_msg_id: int) -> None:
    from . import store
    try:
        store.audit(run["user_id"], "chat.turn", "conversation", f"conv:{run['conversation_id']}",
                    detail={"lens": "interrupted", "message_id_assistant": assistant_msg_id},
                    outcome="error", severity="warning")
    except Exception as e:
        _log.warning("中断したターンの監査を残せませんでした（best-effort）: %s", e)


# 回収を 1 つだけ走らせる advisory lock の鍵（専用の接続で持つ）。
RECOVER_LOCK_KEY = 0x5348_4348_4154_0002
# 公開済みの依頼が取り出されないまま、この秒数を過ぎたら（同じ版の生きている回答のワーカーが居なければ）中断にする。
QUEUED_ORPHAN_SECONDS = 30.0
# 会話が決まる前の予約のまま、この秒数を過ぎたら消す。
RESERVATION_STALE_SECONDS = 60.0
# 周期の回収の間隔（秒）。
RECOVER_INTERVAL_SECONDS = 10.0


def recovery_needed() -> bool:
    """回収の対象になりうる行（チャットのターンと外部ジョブ）があるか（専用の接続を開かない軽い問い合わせ 1 つ）。"""
    from .store import workers
    return chat_runs.has_recovery_candidates(queued_seconds=QUEUED_ORPHAN_SECONDS,
                                             reservation_seconds=RESERVATION_STALE_SECONDS,
                                             beat_stale_seconds=workers.STALE_SEC,
                                             also=(store_jobs.ORPHAN_CANDIDATES_SQL,))


def recover_if_needed() -> list[str]:
    """回収の対象になりうる行があるときだけ回収する（`recover_unfinished`）。"""
    return recover_unfinished() if recovery_needed() else []


def recover_loop(stop: threading.Event) -> None:
    """`RECOVER_INTERVAL_SECONDS` ごとに `recover_if_needed` を呼ぶ（`stop` が立つまで・例外は記録して続ける）。"""
    failures = 0
    while not stop.wait(RECOVER_INTERVAL_SECONDS):
        try:
            recovered = recover_if_needed()
            if recovered:
                _log.warning("持ち主の居ないチャットを回収しました: turn_ids=%s", recovered)
            failures = 0
        except Exception as e:
            failures += 1
            if failures <= 3:
                _log.warning("持ち主の居ないチャットの回収に失敗しました: %s: %s", type(e).__name__, e)


def recover_unfinished() -> list[str]:
    """持ち主の居ないターンを回収する。中断にした・消した turn_id を返す。ほかが回収中（lock を取れない）なら何もしない。
    ① `running` で持ち主が空か死んでいる行を中断（`process_exit`）にする（持ち主が生きている行は触らない）
    ② 公開済みの `queued` のまま `QUEUED_ORPHAN_SECONDS` を過ぎ、同じ版の生きている回答のワーカーが居ない行を、取り出してから質問を保存して中断（`no_worker`）にする
    ③ 予約のまま `RESERVATION_STALE_SECONDS` を過ぎた行を消す ④ 持ち主の居ない外部ジョブを回収する（`_recover_jobs`）。
    守ること: 中断は「注記を書く → 状態を中断にする」の順（`interrupt_run`）。
    """
    import psycopg
    from .store.db import _dsn
    recovered: list[str] = []
    conn = psycopg.connect(_dsn(), autocommit=True)
    try:
        if not conn.execute("SELECT pg_try_advisory_lock(%s)", (RECOVER_LOCK_KEY,)).fetchone()[0]:
            return recovered
        try:
            recovered += _recover_running()
            recovered += _recover_queued()
            recovered += chat_runs.drop_stale_reservations(RESERVATION_STALE_SECONDS)
            _recover_jobs()
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (RECOVER_LOCK_KEY,))
    finally:
        conn.close()
    return recovered


def _recover_running() -> list[str]:
    from .store import workers
    dead: dict[str, bool] = {}
    recovered: list[str] = []
    for run in chat_runs.list_running():
        owner = run.get("claimed_by")
        try:
            if owner is not None and owner not in dead:
                dead[owner] = workers.is_dead(owner)
            if (owner is None or dead[owner]) and interrupt_run(run, "process_exit"):
                recovered.append(run["turn_id"])
        except Exception as e:
            _log.warning("実行中のまま残ったチャットの回収に失敗しました: turn_id=%s %s: %s",
                         run.get("turn_id"), type(e).__name__, e)
    return recovered


def _recover_jobs() -> None:
    """持ち主が空か死んでいる外部ジョブを `failed(interrupted)` にし、その枠を返す（失敗は記録して続ける）。"""
    try:
        ids = store_jobs.recover_orphaned()
        if ids:
            _log.warning("持ち主の居ない外部ジョブを failed(interrupted) にしました: job_ids=%s", ids)
    except Exception as e:
        _log.warning("持ち主の居ない外部ジョブの回収に失敗しました: %s: %s", type(e).__name__, e)


def live_answer_versions() -> set:
    """生きている（心拍が新しく・停止中でなく・生死の lock が持たれている）回答のワーカーの版。"""
    from .store import workers
    return {w["app_version"] for w in workers.list_live("answer")
            if w["state"] != "stopping" and not workers.is_dead(w["worker_id"])}


def answer_worker_alive(version: str | None) -> bool:
    """版 `version` の生きている回答のワーカーが居るか（受付の断りと、取り出されない依頼の回収が同じ判定を使う）。"""
    return version in live_answer_versions()


def _recover_queued() -> list[str]:
    import uuid
    stale = chat_runs.list_stale_queued(QUEUED_ORPHAN_SECONDS)
    if not stale:
        return []
    live = live_answer_versions()
    holder = f"recover:{uuid.uuid4().hex[:12]}"
    recovered: list[str] = []
    for row in stale:
        if row["app_version"] in live:
            continue
        try:
            run = chat_runs.take_queued(row["turn_id"], holder)
            if run is None:
                continue
            _save_question(run)
            if interrupt_run(run, "no_worker"):
                recovered.append(run["turn_id"])
        except Exception as e:
            _log.warning("取り出されないまま残ったチャットの回収に失敗しました: turn_id=%s %s: %s",
                         row.get("turn_id"), type(e).__name__, e)
    return recovered


def _save_question(run: dict) -> None:
    """取り出されなかったターンの質問を、実行が保存するときと同じ形で会話に残す。"""
    from . import send_target, store
    cid = run["conversation_id"]
    if cid is None:
        return
    request = run["request"] or {}
    personal = bool(request.get("personal"))
    if personal:   # 守ること: 質問を保存する前に会話を個人扱いにする
        store.set_contains_personal_workspace(cid)
    store.add_message(cid, "user", request.get("message") or "", personal=personal,
                      sent_to=send_target.UNSENT)
