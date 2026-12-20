"""チャットターンの状態を DB に置く形（`chat_turns`・`store.chat_runs`・`store.chat_events`）の試験（実 Postgres・down なら skip）。

別のプロセスに当たるものは、プールを通さない別の接続で行を読み書きして作る。
"""
from __future__ import annotations

import contextlib
import json
import os
import socket
import threading
import time
import uuid
from datetime import datetime, timezone

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import psycopg  # noqa: E402
import pytest  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402
from psycopg.types.json import Json  # noqa: E402

import _answer_loop as AL  # noqa: E402
from sherpa import chat_run_journal as J  # noqa: E402
from sherpa import chat_turns as CT  # noqa: E402
from sherpa import exec_event as EE  # noqa: E402
from sherpa import store  # noqa: E402
from sherpa import turn_runner  # noqa: E402
from sherpa.store import chat_events, chat_runs  # noqa: E402
from sherpa.store.db import _dsn  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _loop():
    """受付が表に置いた依頼を取り出して実行する回答のワーカーを、このプロセスで動かす。"""
    loop = AL.AnswerLoop().start()
    yield loop
    loop.close()


@pytest.fixture
def db():
    try:
        store.init_schema()
    except Exception as e:
        pytest.skip(f"DB down: {e}")
    chat_runs._ensure_table()


@pytest.fixture
def other():
    """別のプロセスに当たる接続（プールを通さない）。"""
    with psycopg.connect(_dsn(), autocommit=True, row_factory=dict_row) as c:
        yield c


@pytest.fixture
def gate():
    """合図があるまで終わらない run_fn を作る。後片付けで合図を出してスレッドの終わりを待つ。"""
    release = threading.Event()
    started: list = []

    def make(cid=None):
        def run(stop_event, emit):
            emit({"type": "node", "id": "x", "kind": "think", "label": "x", "detail": "x", "status": "done"})
            while not release.is_set() and not stop_event.is_set():
                time.sleep(0.01)
        return run

    make.started = started
    yield make
    release.set()
    for t in started:
        assert AL.wait_done(t.turn_id)


def _conv(uid: str) -> int:
    cid = store.create_conversation(user_id=uid, world="v1", title="turns")["id"]
    store.add_message(cid, "user", "調べて")
    return cid


def _uid() -> str:
    return f"u-{uuid.uuid4().hex[:8]}"


def _start(gate, uid, cid=None, *, known=False):
    cid = cid if cid is not None else _conv(uid)
    t = AL.start_turn(uid=uid, conversation_factory=lambda: cid, run_fn_factory=lambda c: gate(c),
                      known_conversation_id=cid if known else None)
    gate.started.append(t)
    return t


def _until(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return False


def _reserved_row(uid: str, cid: int | None) -> str:
    turn_id = uuid.uuid4().hex
    assert chat_runs.reserve_turn(turn_id=turn_id, user_id=uid, started_at=datetime.now(timezone.utc),
                                  conversation_id=cid, scope_paths=None, max_per_user=99, max_global=999) is None
    return turn_id


def _event_row() -> str:
    """会話の決まった実行中の行（出来事の読み書きの試験用）。"""
    uid = _uid()
    return _reserved_row(uid, _conv(uid))


def _events(turn_id: str) -> list[dict]:
    return [json.loads(b) for _, b in chat_events.read_after(turn_id, 0)[1]]


# ===== 出来事の表 =====

def _v2_node() -> dict:
    return EE.build_event("tool-1", "tool", "検索", "詳細", "done", event_type="tool_started",
                          parent_id="agent-1", run_id="run-1", agent_run_id="sub:worker1:1",
                          parent_agent_run_id="main", task_id="task-1", phase="gather", seq=2,
                          metrics={"tool_bytes": 42}, evidence_ids=["ev-1", "ev-2"])


def test_events_carry_payloads_unmodified_in_order_without_dedup(db):
    """v1・v2 のノードが混ざっても、同じ id が 2 回来ても、中身を解釈せずに順に全部運ぶ。SSE に流す文字列は JSON の直列化そのもの。"""
    tid = _event_row()
    v1 = {"type": "node", "id": "tool-1", "kind": "tool", "label": "検索", "detail": "active", "status": "active"}
    v2 = _v2_node()
    again = {**v1, "detail": "done", "status": "done"}
    for p in (v1, v2, again):
        assert chat_events.append(tid, p)
    done, rows = chat_events.read_after(tid, 0)
    assert done is False and [s for s, _ in rows] == [1, 2, 3]
    assert [json.loads(b) for _, b in rows] == [v1, v2, again]
    assert rows[1][1] == json.dumps(v2, ensure_ascii=False, default=str)
    assert [s for s, _ in chat_events.read_after(tid, 2)[1]] == [3]


def test_event_trim_by_count_keeps_first_and_latest_and_counts_dropped(db, monkeypatch):
    monkeypatch.setattr(chat_events, "MAX_EVENTS", 5)
    tid = _event_row()
    chat_events.append(tid, {"type": "trace_meta", "trace_version": 2})
    for i in range(10):
        chat_events.append(tid, {"type": "node", "id": f"n{i}"})
    out = _events(tid)
    assert out[0] == {"type": "trace_meta", "trace_version": 2}
    assert [e["id"] for e in out[1:]] == ["n6", "n7", "n8", "n9"]
    with store._connect() as c:
        row = c.execute("SELECT event_count, events_trimmed FROM chat_turn_runs WHERE turn_id=%s", (tid,)).fetchone()
    assert (row["event_count"], row["events_trimmed"]) == (5, 6)


def test_event_trim_by_bytes_keeps_first_and_latest(db, monkeypatch):
    monkeypatch.setattr(chat_events, "MAX_BYTES", 5000)
    tid = _event_row()
    first = {"type": "trace_meta", "trace_version": 2}
    chat_events.append(tid, first)
    for i in range(10):
        chat_events.append(tid, {"type": "node", "id": f"n{i}", "detail": "x" * 1000})
    out = _events(tid)
    assert out[0] == first and out[-1]["id"] == "n9"
    assert sum(len(json.dumps(e, ensure_ascii=False).encode()) for e in out) <= 5000


def test_event_trim_degenerate_two_events_stops_safely(db, monkeypatch):
    monkeypatch.setattr(chat_events, "MAX_BYTES", 100)
    tid = _event_row()
    first = {"type": "trace_meta", "trace_version": 2}
    huge = {"type": "node", "id": "huge", "detail": "x" * 1000}
    chat_events.append(tid, first)
    chat_events.append(tid, huge)
    assert _events(tid) == [first, huge]


# ===== 受付と枠 =====

def test_turn_whose_thread_fails_to_start_ends_failed_and_frees_the_slot(db, monkeypatch):
    """取り出したターンのスレッドの起動に失敗したら、行を失敗で終える（枠と会話の重なりが残り続けない）。"""
    uid = _uid()
    cid = _conv(uid)
    real_thread = threading.Thread

    class _Boom(real_thread):
        def start(self):
            if self.name.startswith("sherpa-turn-"):
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(threading, "Thread", _Boom)
    t = AL.start_turn(uid=uid, conversation_factory=lambda: cid, run_fn_factory=lambda c: (lambda stop, emit: None))
    assert AL.wait_done(t.turn_id)
    assert AL.status(t.turn_id) == "failed"
    with store._connect() as c:
        assert c.execute(f"SELECT count(*) AS n FROM chat_turn_runs WHERE user_id=%s AND {chat_runs.UNFINISHED_SQL}",
                         (uid,)).fetchone()["n"] == 0


def test_conversation_factory_failure_cancels_reservation(db):
    uid = _uid()

    def _boom():
        raise RuntimeError("conversation")

    with pytest.raises(RuntimeError):
        AL.start_turn(uid=uid, conversation_factory=_boom, run_fn_factory=lambda c: (lambda stop, emit: None))
    with store._connect() as c:
        assert c.execute("SELECT count(*) AS n FROM chat_turn_runs WHERE user_id=%s", (uid,)).fetchone()["n"] == 0


def test_another_process_turn_counts_for_limits_list_and_stop(db, other, monkeypatch):
    """別のプロセスが足した実行中の行（このプロセスにスレッドが無い）でも、枠の勘定・同じ会話の重なり・実行中の一覧・停止は同じ答えになる。"""
    uid = _uid()
    cid = _conv(uid)
    foreign = uuid.uuid4().hex
    other.execute("INSERT INTO chat_turn_runs (turn_id, conversation_id, conversation_ref, user_id, status, started_at, "
                  "scope_paths) VALUES (%s,%s,%s,%s,'running',now(),%s)", (foreign, cid, cid, uid, Json(["docs/a"])))
    try:
        listed = CT.list_running(uid)
        assert [(t.turn_id, t.conversation_id, t.scope_paths) for t in listed] == [(foreign, cid, ["docs/a"])]
        assert foreign in [t.turn_id for t in CT.list_running("admin", all_users=True)]

        monkeypatch.setattr(CT, "effective_limits", lambda: (1, 100))
        with pytest.raises(CT.TurnLimitError) as ei:
            AL.start_turn(uid=uid, conversation_factory=lambda: cid,
                          run_fn_factory=lambda c: (lambda s, e: None), known_conversation_id=cid)
        assert ei.value.scope == "conversation"
        with pytest.raises(CT.TurnLimitError) as ei:
            AL.start_turn(uid=uid, conversation_factory=lambda: _conv(uid), run_fn_factory=lambda c: (lambda s, e: None))
        assert ei.value.scope == "user"
        n = chat_runs.count_unfinished()
        monkeypatch.setattr(CT, "effective_limits", lambda: (5, n))
        with pytest.raises(CT.TurnLimitError) as ei:
            AL.start_turn(uid=_uid(), conversation_factory=lambda: 1, run_fn_factory=lambda c: (lambda s, e: None))
        assert ei.value.scope == "global"

        monkeypatch.setattr(CT, "STOP_ACK_WAIT_SECONDS", 0.0)
        assert CT.stop_turn(foreign, "someone-else") is False
        assert CT.stop_turn(foreign, uid) is True
        row = other.execute("SELECT stop_requested_at FROM chat_turn_runs WHERE turn_id=%s", (foreign,)).fetchone()
        assert row["stop_requested_at"] is not None
    finally:
        other.execute("UPDATE chat_turn_runs SET status='interrupted', finished_at=now() WHERE turn_id=%s", (foreign,))


def test_reservation_without_conversation_counts_but_is_not_listed(db, monkeypatch):
    uid = _uid()
    tid = _reserved_row(uid, None)
    try:
        assert tid not in [t.turn_id for t in CT.list_running(uid)]
        monkeypatch.setattr(CT, "effective_limits", lambda: (1, 100))
        with pytest.raises(CT.TurnLimitError) as ei:
            AL.start_turn(uid=uid, conversation_factory=lambda: 1, run_fn_factory=lambda c: (lambda s, e: None))
        assert ei.value.scope == "user"
    finally:
        chat_runs.cancel_reservation(tid)


@pytest.mark.parametrize("kind", ["user", "global", "conversation"])
def test_concurrent_receptions_do_not_exceed_limits(db, gate, monkeypatch, kind):
    """受付が同時に来ても、利用者の上限・全体の上限・同じ会話の 1 本を超えない（DB の lock の中で数える）。"""
    uid = _uid()
    base = chat_runs.count_unfinished()
    limits = {"user": (2, 100), "global": (100, base + 2), "conversation": (100, 100)}[kind]
    allowed = 1 if kind == "conversation" else 2
    monkeypatch.setattr(CT, "effective_limits", lambda: limits)
    shared_cid = _conv(uid)
    convs = [_conv(uid) for _ in range(6)]
    barrier = threading.Barrier(6)
    results: list = []

    def _one(i):
        cid = shared_cid if kind == "conversation" else convs[i]
        barrier.wait(5)
        try:
            results.append(_start(gate, uid if kind != "global" else _uid(), cid, known=(kind == "conversation")))
        except CT.TurnLimitError as e:
            results.append(e.scope)

    threads = [threading.Thread(target=_one, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    accepted = [r for r in results if isinstance(r, CT.StartedTurn)]
    assert len(accepted) == allowed
    assert sorted(r for r in results if isinstance(r, str)) == [kind] * (6 - allowed)


# ===== 停止 =====

def test_stop_written_directly_to_db_stops_the_run(db, other):
    """止める依頼を別の接続から DB に直接書くと、見張りが拾って実行が止まり、記録は stopped。"""
    uid = _uid()
    cid = _conv(uid)
    seen = threading.Event()

    def run(stop_event, emit):
        if stop_event.wait(10):
            seen.set()

    t = AL.start_turn(uid=uid, conversation_factory=lambda: cid, run_fn_factory=lambda c: run)
    other.execute("UPDATE chat_turn_runs SET stop_requested_at=now() WHERE turn_id=%s", (t.turn_id,))
    assert seen.wait(5), "見張りが止める依頼を拾わなかった"
    assert AL.wait_done(t.turn_id)
    assert chat_runs.get_run(t.turn_id)["status"] == "stopped"


@pytest.mark.slow
def test_admin_can_stop_other_users_turn_but_plain_user_cannot(db):
    uid = _uid()
    started, release = threading.Event(), threading.Event()
    seen: dict = {}

    def run(stop_event, emit):
        seen["stop"] = stop_event
        started.set()
        while not release.is_set() and not stop_event.is_set():
            time.sleep(0.01)

    t = AL.start_turn(uid=uid, conversation_factory=lambda: _conv(uid), run_fn_factory=lambda c: run)
    try:
        assert started.wait(5)
        assert CT.stop_turn(t.turn_id, "u-other") is False
        time.sleep(turn_runner.STOP_WATCH_SECONDS * 2)
        assert not seen["stop"].is_set()
        assert CT.stop_turn(t.turn_id, "u-admin", is_admin=True) is True
        assert seen["stop"].is_set(), "停止の受付が、実行の側に届く前に返った"
    finally:
        release.set()
        assert AL.wait_done(t.turn_id)


def test_uncaught_timeout_and_transport_errors_get_their_own_message(db):
    """未捕捉の例外は、型から timeout／通信失敗が分かるときだけ固定文を分ける（それ以外は従来の文）。記録は failed。"""
    uid = _uid()

    def _message(exc):
        def _run(stop, emit):
            raise exc
        t = AL.start_turn(uid=uid, conversation_factory=lambda: _conv(uid), run_fn_factory=lambda cid: _run)
        assert AL.wait_done(t.turn_id)
        assert chat_runs.get_run(t.turn_id)["status"] == "failed"
        return [e for e in _events(t.turn_id) if e.get("type") == "error"][-1]["message"]

    assert "タイムアウト" in _message(TimeoutError("t"))
    assert "通信に失敗" in _message(socket.gaierror("dns"))
    assert _message(ValueError("x")) == "内部エラーが発生しました。もう一度お試しください。"


# ===== 完了したターンの出来事の掃除 =====

def _finished_turn(uid: str, pad: int = 10) -> CT.StartedTurn:
    def run(stop, emit):
        emit({"type": "node", "pad": "x" * pad})
    t = AL.start_turn(uid=uid, conversation_factory=lambda: _conv(uid), run_fn_factory=lambda c: run)
    assert AL.wait_done(t.turn_id)
    return t


def test_finished_turn_events_vanish_after_ttl_and_stream_answers_like_before(db, other):
    """完了から 600 秒を過ぎたターンは、購読できない（None＝404）。次の受付で出来事の行も消える。"""
    uid = _uid()
    t = _finished_turn(uid)
    assert CT.iter_sse(t.turn_id, uid, 0) is not None
    other.execute("UPDATE chat_turn_runs SET finished_at = now() - make_interval(secs => %s) WHERE turn_id=%s",
                  (CT.COMPLETED_TTL_SECONDS + 1, t.turn_id))
    assert CT.get_turn(t.turn_id) is None and CT.iter_sse(t.turn_id, uid, 0) is None
    _finished_turn(uid)   # 受付が掃除を走らせる
    assert other.execute("SELECT count(*) AS n FROM chat_turn_events WHERE turn_id=%s",
                         (t.turn_id,)).fetchone()["n"] == 0
    assert chat_runs.get_run(t.turn_id)["status"] == "completed"   # 実行の記録は残す
    assert CT.iter_sse(t.turn_id, uid, 0) is None


def test_finished_events_over_total_budget_are_dropped_oldest_first_but_running_kept(db, gate, monkeypatch):
    uid = _uid()
    chat_events.sweep_finished(CT.COMPLETED_TTL_SECONDS, 0)   # ほかの試験の完了ターンを先に外す
    running = _start(gate, uid)
    chat_events.append(running.turn_id, {"type": "node", "pad": "x" * 5000})
    old, mid, new = (_finished_turn(uid, 1000) for _ in range(3))
    with store._connect() as c:
        size = c.execute("SELECT event_bytes FROM chat_turn_runs WHERE turn_id=%s", (new.turn_id,)).fetchone()
    monkeypatch.setattr(CT, "COMPLETED_MAX_BYTES", size["event_bytes"] + 10)
    CT._sweep()
    alive = {x.turn_id for x in (old, mid, new, running) if CT.get_turn(x.turn_id) is not None}
    assert alive == {new.turn_id, running.turn_id}


def _failed_turn(uid: str, *, save_answer: bool) -> tuple[str, int]:
    """調査の記録を出してから失敗で終わるターン（`save_answer` なら失敗の前に会話へ回答を保存する）。"""
    cid = _conv(uid)

    def run(stop, emit):
        emit({"type": "node", "id": "n1", "kind": "think", "label": "調べる", "detail": "x" * 1000, "status": "done"})
        if save_answer:
            store.add_message(cid, "assistant", "途中までの回答")
        raise ValueError("x")
    t = AL.start_turn(uid=uid, conversation_factory=lambda: cid, run_fn_factory=lambda c: run)
    assert AL.wait_done(t.turn_id)
    assert chat_runs.get_run(t.turn_id)["progress"], "途中記録が残っていない（試験の前提）"
    return t.turn_id, cid


def test_progress_of_finished_turn_is_dropped_after_ttl_only_when_its_answer_is_in_the_conversation(db, other):
    """失敗で終わったターンの途中記録は、会話への保存が済んでいれば保持を過ぎた掃除で外れる。保持の間と、会話に保存されていないものは残す。"""
    uid = _uid()
    saved, saved_cid = _failed_turn(uid, save_answer=True)
    unsaved, unsaved_cid = _failed_turn(uid, save_answer=False)
    recent, _ = _failed_turn(uid, save_answer=True)
    shift = CT.COMPLETED_TTL_SECONDS + 60
    other.execute("UPDATE chat_turn_runs SET started_at = started_at - make_interval(secs => %s), "
                  "finished_at = finished_at - make_interval(secs => %s) WHERE turn_id = ANY(%s)",
                  (shift, shift, [saved, unsaved]))
    other.execute("UPDATE messages SET created_at = created_at - make_interval(secs => %s) WHERE conversation_id = ANY(%s)",
                  (shift, [saved_cid, unsaved_cid]))
    CT._sweep()
    assert chat_runs.get_run(saved)["progress"] is None, "保存済みのターンの途中記録が残った"
    assert chat_runs.get_run(unsaved)["progress"], "会話に保存されていないターンの途中記録を外した"
    assert chat_runs.get_run(recent)["progress"], "保持の間に途中記録を外した"


def test_recover_removes_reservation_without_touching_any_conversation(db, other):
    tid = _reserved_row(_uid(), None)
    other.execute("UPDATE chat_turn_runs SET started_at = now() - make_interval(secs => %s) WHERE turn_id=%s",
                  (J.RESERVATION_STALE_SECONDS + 1, tid))
    assert tid in J.recover_unfinished()
    assert chat_runs.get_run(tid) is None


# ===== 書けなかった後始末・実行中の会話の削除 =====

def _fail_first(monkeypatch, module, name: str, times: int) -> list:
    """`module.name` を、最初の `times` 回だけ DB の失敗に見せる。呼ばれた回数を返すリストを返す。"""
    real = getattr(module, name)
    calls: list = []

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) <= times:
            raise psycopg.OperationalError("db down")
        return real(*a, **k)
    monkeypatch.setattr(module, name, flaky)
    return calls


def _status(turn_id: str):
    run = chat_runs.get_run(turn_id)
    return run["status"] if run else None


@pytest.mark.slow
def test_finish_write_failure_is_rewritten_when_db_returns(db, monkeypatch):
    """終わりの状態の書き込みが失敗しても、DB が戻れば行が終わりになり、枠が戻り、同じ会話へ送信でき、購読が終わる。"""
    uid = _uid()
    cid = _conv(uid)
    monkeypatch.setattr(CT, "effective_limits", lambda: (1, 100))
    _fail_first(monkeypatch, chat_runs, "finish_run", 3)
    t = AL.start_turn(uid=uid, conversation_factory=lambda: cid, run_fn_factory=lambda c: (lambda s, e: None),
                      known_conversation_id=cid)
    assert AL.wait_done(t.turn_id)
    assert _until(lambda: _status(t.turn_id) == "completed"), "書けなかった終わりの状態が書き直されない"
    assert list(CT.iter_sse(t.turn_id, uid, 0)) == []   # 終わりまで読んで止まる
    t2 = AL.start_turn(uid=uid, conversation_factory=lambda: cid, run_fn_factory=lambda c: (lambda s, e: None),
                       known_conversation_id=cid)
    assert AL.wait_done(t2.turn_id)


def test_cancel_failure_keeps_original_error_and_is_rewritten(db, monkeypatch):
    """予約の取り消しが失敗しても元の例外がそのまま上がり、DB が戻れば予約の行が消える。"""
    uid = _uid()
    _fail_first(monkeypatch, chat_runs, "cancel_reservation", 1)

    def _boom():
        raise ValueError("会話を作れない")

    with pytest.raises(ValueError, match="会話を作れない"):
        AL.start_turn(uid=uid, conversation_factory=_boom, run_fn_factory=lambda c: (lambda s, e: None))

    def _left():
        with store._connect() as c:
            return c.execute("SELECT count(*) AS n FROM chat_turn_runs WHERE user_id=%s", (uid,)).fetchone()["n"]
    assert _until(lambda: _left() == 0), "取り消せなかった予約の行が残っている"


def test_deleting_conversation_while_running_is_refused_and_allowed_after_the_run_ends(db):
    """実行中の会話の削除は断られ（会話・メッセージ・実行の記録は変わらない）、実行が終わった後は消せて、終わった記録も一緒に消える。"""
    uid = _uid()
    release = threading.Event()
    cid = _conv(uid)

    def run(stop, emit):
        release.wait(10)
        store.add_message(cid, "assistant", "回答")

    t = AL.start_turn(uid=uid, conversation_factory=lambda: cid, run_fn_factory=lambda c: run)
    try:
        with pytest.raises(store.ConversationBusy):
            store.delete_conversation(cid, user_id=uid)
        assert store.owns_conversation(uid, cid)
        assert chat_runs.get_run(t.turn_id)["conversation_id"] == cid
    finally:
        release.set()
        assert AL.wait_done(t.turn_id)
    assert chat_runs.get_run(t.turn_id)["status"] == "completed"
    assert store.delete_conversation(cid, user_id=uid)
    assert chat_runs.get_run(t.turn_id) is None


def test_reserving_for_a_conversation_deleted_after_the_ownership_check_is_refused_without_a_row(db):
    """所有の確かめの後に消えた（論理削除を含む）会話への予約は、受付の lock の中で断られ（`missing`）、行を足さない。"""
    uid = _uid()
    gone, hidden = _conv(uid), _conv(uid)
    assert store.delete_conversation(gone, user_id=uid)
    with store._connect() as c:
        c.execute("UPDATE conversations SET deleted_at=now() WHERE id=%s", (hidden,))
    for cid in (gone, hidden):
        turn_id = uuid.uuid4().hex
        assert chat_runs.reserve_turn(turn_id=turn_id, user_id=uid, started_at=datetime.now(timezone.utc),
                                      conversation_id=cid, scope_paths=None, max_per_user=99,
                                      max_global=999) == "missing"
        assert chat_runs.get_run(turn_id) is None


def test_deleting_conversation_deletes_finished_run_records_with_events(db):
    uid = _uid()
    t = _finished_turn(uid)
    cid = t.conversation_id
    assert store.delete_conversation(cid, user_id=uid)
    assert chat_runs.get_run(t.turn_id) is None
    with store._connect() as c:
        assert c.execute("SELECT count(*) AS n FROM chat_turn_events WHERE turn_id=%s",
                         (t.turn_id,)).fetchone()["n"] == 0


def _slot_held(job_id: str) -> bool:
    with store._connect() as c:
        return c.execute("SELECT 1 FROM codex_job_slots WHERE job_id=%s", (job_id,)).fetchone() is not None


def test_job_slot_release_failure_is_rewritten_when_db_returns(db, monkeypatch):
    from sherpa import codex_jobs_worker
    from sherpa.store import codex_jobs as store_jobs
    job_id = f"slot-{uuid.uuid4().hex[:8]}"
    with store._connect() as c:
        c.execute("INSERT INTO codex_job_slots (job_id) VALUES (%s)", (job_id,))
    _fail_first(monkeypatch, store_jobs, "release_slot", 1)
    codex_jobs_worker._release_slot(job_id)
    assert _until(lambda: not _slot_held(job_id)), "返せなかった枠が書き直されない"


def test_job_claim_reply_lost_after_commit_fails_the_job_and_returns_its_slot(db, monkeypatch):
    """外部の仕事の取り出しが DB で確定した後に応答を失っても、次の回でその仕事を失敗にして枠を返す（生きている持ち主の枠が減ったまま残らない）。"""
    from sherpa import codex_jobs_worker as JW
    from sherpa.store import api_keys
    from sherpa.store import codex_jobs as store_jobs
    key = api_keys.insert_api_key(f"h-{uuid.uuid4().hex}", "sk_test", "claim-lost", "test")
    owner = f"answer:test-claim-lost:{uuid.uuid4().hex[:6]}"
    job_id = f"lost-{uuid.uuid4().hex[:8]}"

    def claim_committed_then_lost(max_global, *, owner):
        with store._connect() as c:
            c.execute("INSERT INTO codex_jobs (id, key_id, world, query, status, claimed_by, started_at) "
                      "VALUES (%s,%s,'v1','q','running',%s, now())", (job_id, key["id"], owner))
            c.execute("INSERT INTO codex_job_slots (job_id) VALUES (%s)", (job_id,))
        raise psycopg.OperationalError("server closed the connection unexpectedly")

    monkeypatch.setattr(JW, "_owner", owner)
    monkeypatch.setattr(JW, "_claim_unsure", False)
    monkeypatch.setattr(JW, "_max_global", lambda: 8)
    monkeypatch.setattr(store_jobs, "claim_queued_jobs_within", claim_committed_then_lost)
    try:
        with pytest.raises(psycopg.OperationalError):
            JW.dispatch_cycle()
        monkeypatch.setattr(store_jobs, "claim_queued_jobs_within", lambda max_global, *, owner: [])
        JW.dispatch_cycle()
        assert store_jobs.get_job(job_id)["status"] == "failed"
        assert not _slot_held(job_id), "取り出した仕事の枠が戻らない"
    finally:
        with store._connect() as c:
            c.execute("DELETE FROM codex_job_slots WHERE job_id=%s", (job_id,))


def test_recovery_returns_slots_of_dead_owners_only_even_for_cancelled_jobs(db):
    """取消で `cancelled` になった後、枠を返す前に持ち主が死んだジョブの枠も、回収が返す。持ち主が生きているジョブの枠は残す。"""
    from sherpa.store import api_keys
    from sherpa.store import workers as store_workers
    key = api_keys.insert_api_key(f"h-{uuid.uuid4().hex}", "sk_test", "slot-recover", "test")
    live_owner, dead_owner = (f"answer:test-{n}:{uuid.uuid4().hex[:6]}" for n in ("live", "dead"))
    live_job, dead_job = (f"slot-{uuid.uuid4().hex[:8]}" for _ in range(2))
    with store._connect() as c:
        for job_id, owner in ((live_job, live_owner), (dead_job, dead_owner)):
            c.execute("INSERT INTO codex_jobs (id, key_id, world, query, status, claimed_by, finished_at) "
                      "VALUES (%s,%s,'v1','q','cancelled',%s, now())", (job_id, key["id"], owner))
            c.execute("INSERT INTO codex_job_slots (job_id) VALUES (%s)", (job_id,))
    holder = store_workers.hold_liveness_lock(live_owner)
    try:
        J.recover_unfinished()
        assert not _slot_held(dead_job), "死んだ持ち主の枠が返らない"
        assert _slot_held(live_job), "生きている持ち主の枠を返した"
    finally:
        holder.close()
        with store._connect() as c:
            c.execute("DELETE FROM codex_job_slots WHERE job_id = ANY(%s)", ([live_job, dead_job],))


def test_turn_whose_conversation_was_deleted_still_lists_stops_and_streams_to_the_end(db, other, monkeypatch):
    """実行中に会話の行が消えても（利用者の削除は断るため、行を直接消す）、ターンは元の会話の番号で一覧に出て（本人・管理者）、止められて枠が戻り、
    購読は終わりの出来事まで流れて終わる。完了の後、保持の間は取得でき、保持を過ぎると行が残らない。"""
    uid = _uid()
    cid = _conv(uid)

    def run(stop, emit):
        emit({"type": "node", "id": "n1"})
        stop.wait(10)
        emit({"type": "stopped", "conversation_id": cid})

    t = AL.start_turn(uid=uid, conversation_factory=lambda: cid, run_fn_factory=lambda c: run)
    assert _until(lambda: chat_events.read_after(t.turn_id, 0)[1])
    with store._connect() as c:
        c.execute("DELETE FROM conversations WHERE id=%s", (cid,))
    assert [(x.turn_id, x.conversation_id) for x in CT.list_running(uid)] == [(t.turn_id, cid)]
    assert (t.turn_id, cid) in [(x.turn_id, x.conversation_id) for x in CT.list_running("admin", all_users=True)]
    gen = CT.iter_sse(t.turn_id, uid, 0)
    assert gen is not None, "会話を消したら購読できなくなった"
    before = chat_runs.count_unfinished()
    assert CT.stop_turn(t.turn_id, "admin", is_admin=True) is True
    assert AL.wait_done(t.turn_id)
    assert AL.status(t.turn_id) not in chat_runs.UNFINISHED and chat_runs.count_unfinished() == before - 1
    assert [json.loads(line[6:])["type"] for line in gen if line.startswith("data: ")] == ["node", "stopped"]
    assert CT.get_turn(t.turn_id) is not None and CT.get_turn(t.turn_id).conversation_id == cid
    other.execute("UPDATE chat_turn_runs SET finished_at = now() - make_interval(secs => %s) WHERE turn_id=%s",
                  (CT.COMPLETED_TTL_SECONDS + 1, t.turn_id))
    CT._sweep()
    assert chat_runs.get_run(t.turn_id) is None


@pytest.fixture
def delayed_model(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from _fake_bin import write_fake

    first, second = _uid(), _uid()
    arrived = {uid: threading.Event() for uid in (first, second)}
    release = threading.Event()

    class Model(BaseHTTPRequestHandler):
        def do_GET(self):
            uid = self.path[1:]
            if uid == "disconnect":
                return
            if not arrived[uid].is_set():
                arrived[uid].set()
                if not release.wait(15) or uid == first:
                    return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(f"answer-{uid}".encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    port = server.server_port
    write_fake(tmp_path / "codex", f"""#!/usr/bin/env python3
import json, pathlib, sys
from http.client import HTTPConnection
sys.stdin.read()
uid = pathlib.Path.cwd().parents[2].name
client = HTTPConnection("127.0.0.1", {port}, timeout=12)
client.request("GET", "/" + uid)
answer = client.getresponse().read().decode()
print(json.dumps(dict(type="item.completed", item=dict(id="1", type="agent_message", text=answer))))
""")
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("SHERPA_USERS_DIR", str(tmp_path / "users"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield first, second, arrived, release, port
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.slow
def test_local_turns_isolate_stop_scope_and_answers(db, delayed_model, monkeypatch):
    """一人の停止・通信断で空いた枠は再利用でき、もう一人の回答は続く。"""
    from http.client import HTTPConnection

    from sherpa import agents

    first, second, arrived, release, port = delayed_model
    limit = chat_runs.count_unfinished() + 2
    monkeypatch.setattr(CT, "effective_limits", lambda: (1, limit))

    def start(uid, disconnect=False):
        def run(stop, emit):
            if disconnect:
                with contextlib.closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                    client.request("GET", "/disconnect")
                    client.getresponse()
                return
            ctx = agents.Ctx(message="架空の質問", world="v1", uid=uid, stop_event=stop,
                             scope_meta={"world": "v1", "scope_paths": [uid], "source": "explicit"},
                             route=lambda msg: {"lens": "qa", "input": msg, "reason": "test", "confident": True})
            provider = agents.CodexProvider(model="fake-local", ollama_base_url=f"http://127.0.0.1:{port}")
            for event in provider.run(ctx):
                if event["type"] == "_result":
                    emit({"type": "answer", "message": event["env"]["headline"]})

        return AL.start_turn(uid=uid, conversation_factory=lambda: _conv(uid), scope_paths=[uid],
                             run_fn_factory=lambda cid: run).turn_id

    a, b = start(first), start(second)
    assert all(event.wait(5) for event in arrived.values())
    assert [(t.turn_id, t.scope_paths) for t in CT.list_running(first)] == [(a, [first])]
    assert [(t.turn_id, t.scope_paths) for t in CT.list_running(second)] == [(b, [second])]
    assert CT.iter_sse(b, first, 0) is None
    assert not CT.stop_turn(b, first)
    assert CT.stop_turn(a, first)
    assert AL.wait_done(a) and AL.status(a) == "stopped"
    failed = start(first, disconnect=True)
    assert AL.wait_done(failed) and AL.status(failed) == "failed"
    assert AL.status(b) == "running"
    next_turn = start(first)
    assert AL.wait_done(next_turn) and AL.status(next_turn) == "completed"
    assert f"answer-{first}" in str(_events(next_turn))
    assert f"answer-{second}" not in str(_events(next_turn))
    assert AL.status(b) == "running"
    release.set()
    assert AL.wait_done(b) and AL.status(b) == "completed"
    assert f"answer-{second}" in str(_events(b))
    assert f"answer-{first}" not in str(_events(b))
    assert f"answer-{second}" not in str(_events(a))
    assert chat_runs.count_unfinished() == limit - 2
