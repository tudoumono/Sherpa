"""チャットターンの受付の側（覗き窓方式）。送信で受け付けたターンを表に置き、回答のワーカー（`answer_worker`）が取り出して最後まで実行する。
設計: docs/design/chat.md「停止と同時実行」

- HTTP（SSE）購読の有無に関わらず最後まで走り、messages/trace/監査は `chat_service` の既存ロジックで DB に永続する。
- ターンの状態は DB にある: 受付・依頼の中身・実行中の一覧・停止の依頼は `chat_turn_runs`（`store.chat_runs`）、思考イベントは `chat_turn_events`（`store.chat_events`）。
  受付から実行へ渡るのは表の行だけ。
  購読・停止・実行中の一覧・枠の勘定・同じ会話の重なりは、プロセスの中の値を見ない。
- SSE 購読（`GET /chat/turns/{id}/stream`）は出来事の表を cursor から読み、短い間隔で続きを読む。切断してもターンは止まらない。
- 停止は `stop_turn` が行に止める依頼を書き、実行の側（`turn_runner`）の見張りが自分の実行の `threading.Event` を立てる。
- このモジュールは受付の側（予約・公開・一覧・停止の依頼・購読）。取り出しは `answer_worker`、スレッドの起動・止める合図・通常の停止は `turn_runner`。
  受付・一覧・重なり・枠の判定に `turn_runner` の手元の値は使わない（`turn_runner.must_write` は予約の取り消しを必ず届かせるためだけに使う）。
- 完了ターンの出来事は、受付のときに TTL（`COMPLETED_TTL_SECONDS`）を過ぎたもの、完了ターンの合計が `COMPLETED_MAX_BYTES` を超えた分（古い順）を捨てる。
- 実行の記録（途中経過・終わりの状態）は `chat_run_journal` が DB に残す。プロセスが消えたときの回収は `chat_run_journal.recover_unfinished`、通常の停止は `turn_runner.shutdown_turns`。
- 外部ジョブ（`codex_jobs_worker.py`）の実行枠も全体の上限に合算する（`store.codex_jobs.claim_queued_jobs_within`）。
"""
from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterator

from . import turn_runner
from .store import chat_events, chat_runs

_log = logging.getLogger("sherpa")

# 同時実行の上限。超過は呼び出し側で 429 に変換する（TurnLimitError）。管理画面（system_settings）で上書きでき、下の 2 定数は未設定/DB 不達時の既定（`effective_limits()`）。
MAX_TURNS_PER_USER = 2
MAX_TURNS_GLOBAL = 8

# 完了ターンの出来事の保持時間（秒）。再接続の猶予のみ。
COMPLETED_TTL_SECONDS = 600
# 完了ターンの出来事の合計の保持上限（バイト）。超えたら完了の古い順に捨てる。
COMPLETED_MAX_BYTES = 32_000_000
# 購読が出来事の表の続きを読む間隔（秒）。
SSE_POLL_SECONDS = 0.2
# 停止の受付が、実行の側に依頼が届くのを待つ上限（秒）と、確かめる間隔（秒）。
STOP_ACK_WAIT_SECONDS = 3.0
_STOP_ACK_POLL_SECONDS = 0.05


class NoAnswerWorkerError(Exception):
    """同じ版の生きている回答のワーカーが居ない（呼び出し側で 503 に変換する）。"""


class ConversationGoneError(Exception):
    """続けようとした会話が、受付の lock の中で見ると消えていた（呼び出し側で 404 に変換する）。"""


class TurnLimitError(Exception):
    """同時実行数の上限超過（呼び出し側で 429 に変換する）。"""

    def __init__(self, scope: str):
        self.scope = scope   # "user" | "global" | "conversation"
        super().__init__(f"chat turn limit exceeded: {scope}")


@dataclass
class Turn:
    """DB から読んだターン 1 件（購読・実行中の一覧・停止の確かめに使う欄）。"""
    turn_id: str
    uid: str
    conversation_id: int | None
    started_at: datetime
    scope_paths: list[str] | None
    done: bool
    scope_all: bool = False


@dataclass
class StartedTurn:
    """`start_turn` が受け付けたターン（呼び出し側へ返す）。"""
    turn_id: str
    uid: str
    conversation_id: int
    started_at: datetime
    scope_paths: list[str] | None


def _turn(row: dict) -> Turn:
    raw = row["scope_paths"]
    paths, is_all = (raw.get("scope_paths"), bool(raw.get("scope_all"))) if isinstance(raw, dict) else (raw, False)
    return Turn(turn_id=row["turn_id"], uid=row["user_id"], conversation_id=row["conversation_id"],
                started_at=row["started_at"], scope_paths=paths,
                done=row["status"] not in chat_runs.UNFINISHED, scope_all=is_all)


def _expired(row: dict) -> bool:
    """出来事を捨てた、または完了から TTL を過ぎたターン（購読・取得では無いものとして扱う）。"""
    if row["events_cleared"]:
        return True
    fin = row["finished_at"]
    return (row["status"] not in chat_runs.UNFINISHED and fin is not None
            and datetime.now(timezone.utc) - fin > timedelta(seconds=COMPLETED_TTL_SECONDS))


def _sweep() -> None:
    try:
        chat_events.sweep_finished(COMPLETED_TTL_SECONDS, COMPLETED_MAX_BYTES)
    except Exception as e:
        _log.warning("完了したチャットの出来事の掃除に失敗しました（受付は続けます）: %s: %s", type(e).__name__, e)


def _clamped_setting_int(raw, lo: int, hi: int) -> int | None:
    """system_settings の生値を整数として検証する（循環 import 回避のため別実装）。型不正・範囲外は None（組み込みの既定へ倒す）。"""
    if raw is None:
        return None
    try:
        iv = int(raw)
    except (TypeError, ValueError):
        return None
    return iv if lo <= iv <= hi else None


def effective_limits() -> tuple[int, int]:
    """同時実行上限の実効値 `(per_user, global)`。ターン受付のたびに解決し、`start_turn` が受付の lock を取る前に呼ぶ。
    system_settings の `chat_max_turns_per_user`／`chat_max_turns_global` → 無効・未設定・DB 不達なら組み込みの既定（fail-open）。
    """
    try:
        from . import store
        sysset = store.get_system_settings() or {}
    except Exception:
        sysset = {}
    per_user = _clamped_setting_int(sysset.get("chat_max_turns_per_user"), 1, 16)
    glob = _clamped_setting_int(sysset.get("chat_max_turns_global"), 1, 64)
    return (per_user if per_user is not None else MAX_TURNS_PER_USER,
            glob if glob is not None else MAX_TURNS_GLOBAL)


def start_turn(*, uid: str,
               conversation_factory: Callable[[], int],
               request: dict,
               known_conversation_id: int | None = None,
               scope_paths: list[str] | None = None,
               scope_all: bool = False,
               ) -> StartedTurn:
    """新規ターンを受け付ける（予約方式）。実行はしない（回答のワーカーが表から取り出して実行する）。上限超過で弾かれるリクエストが会話だけ作る副作用を避ける。
    ⓪ 同じ版の生きている回答のワーカーが居なければ `NoAnswerWorkerError`（行も会話も作らない）。
    ① 完了ターンの出来事を掃除し、受付の lock の中で枠を数えて `queued` の予約の行を足す（会話は未確定なら NULL）。上限超過は `TurnLimitError`（会話は作られない）。
    ② `conversation_factory()` で会話を確定する ③ 会話・依頼の中身（`request`・`chat_run.turn_request` が作った JSON の辞書）・版を 1 文で書いて公開する。
    ②③ が失敗したら予約を取り消して re-raise する。
    `known_conversation_id` は既存会話への継続と分かっているときだけ渡す。会話が消えていれば `ConversationGoneError`、同じ会話の未完了ターンがあれば `TurnLimitError("conversation")`。
    `scope_paths`・`scope_all` は送信時の範囲（全体と未選択を区別する）で、実行中一覧（`list_running`）に載る。
    `effective_limits()` は受付の lock の前に呼ぶ。
    """
    from . import app_version, chat_run_journal
    max_per_user, max_global = effective_limits()
    version = app_version.current()
    if not chat_run_journal.answer_worker_alive(version):
        raise NoAnswerWorkerError()
    _sweep()
    turn_id = uuid.uuid4().hex
    started_at = datetime.now(timezone.utc)
    refused = chat_runs.reserve_turn(turn_id=turn_id, user_id=uid, started_at=started_at,
                                     conversation_id=known_conversation_id, scope_paths=scope_paths, scope_all=scope_all,
                                     max_per_user=max_per_user, max_global=max_global)
    if refused == "missing":
        raise ConversationGoneError()
    if refused is not None:
        raise TurnLimitError(refused)

    try:
        conversation_id = conversation_factory()
        chat_runs.publish_turn(turn_id, conversation_id, request, version)
    except Exception:
        turn_runner.must_write(lambda: chat_runs.cancel_reservation(turn_id), "予約の取り消し")
        raise
    return StartedTurn(turn_id=turn_id, uid=uid, conversation_id=conversation_id, started_at=started_at,
                       scope_paths=list(scope_paths) if scope_paths is not None else None)


def get_turn(turn_id: str) -> Turn | None:
    """ターン 1 件（会話の番号は始まった会話のもの）。無い・会話に結び付く前の予約・出来事を捨てた・完了から TTL を過ぎたものは None。"""
    row = chat_runs.get_turn(turn_id)
    if row is None or row["conversation_id"] is None or _expired(row):
        return None
    return _turn(row)


def list_running(uid: str, *, all_users: bool = False) -> list[Turn]:
    """指定ユーザーの実行中（未完了）ターン一覧。`all_users` は管理者向けで全員分を返す（呼び出し側で管理者判定済みのときだけ True）。
    会話未確定（予約中）のターンは出さない。
    """
    return [_turn(r) for r in chat_runs.list_unfinished(None if all_users else uid)]


def stop_turn(turn_id: str, uid: str, *, is_admin: bool = False) -> bool:
    """本人の実行中ターンに止める依頼を書く（存在しない/他人/完了済みは False＝存在有無を教えない）。`is_admin` は本人一致を外す。
    依頼を書いたら、実行の側の見張りが合図を立てる（またはターンが終わる）まで `STOP_ACK_WAIT_SECONDS` を上限に待ってから返す。
    """
    if not chat_runs.request_stop(turn_id, uid, any_user=is_admin):
        return False
    deadline = time.monotonic() + STOP_ACK_WAIT_SECONDS
    while time.monotonic() < deadline:
        try:
            if chat_runs.stop_settled(turn_id):
                break
        except Exception as e:
            _log.warning("チャットの停止の届きを確かめられませんでした: turn_id=%s %s: %s", turn_id, type(e).__name__, e)
            break
        time.sleep(_STOP_ACK_POLL_SECONDS)
    return True


def iter_sse(turn_id: str, uid: str, cursor: int, *, wait_timeout: float = 15.0) -> Iterator[str] | None:
    """SSE 本文（`data: ...\n\n`）を cursor から出来事の表を読んで yield する。ターンが終わったら残りを流して終わる。
    存在しない・所有者不一致・期限切れのターンは None（呼び出し側が 404 にする）。
    出来事も終わりも無いまま `wait_timeout` 秒たつと SSE コメント行（`: keepalive`）を yield し、切断済みなら generator を解放する。
    """
    t = get_turn(turn_id)
    if t is None or t.uid != uid:
        return None

    def gen() -> Iterator[str]:
        c = cursor
        quiet_since = time.monotonic()
        while True:
            got = chat_events.read_after(turn_id, c)
            if got is None:
                return  # 行が消えた
            done, events = got
            for seq, body in events:
                c = seq
                yield f"data: {body}\n\n"
            if done:
                return  # 完了済み＝これ以上イベントは増えない
            now = time.monotonic()
            if events:
                quiet_since = now
            elif now - quiet_since >= wait_timeout:
                yield ": keepalive\n\n"  # 切断検知のための keepalive（EventSource はコメント行を無視）
                quiet_since = now
            time.sleep(SSE_POLL_SECONDS)

    return gen()
