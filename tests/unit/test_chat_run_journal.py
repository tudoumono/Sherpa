"""チャットの実行記録（`chat_turn_runs`）の契約テスト（実 Postgres・down なら skip）。

プロセスが消えた状態は「記録を running のまま残す」ことで作り、起動時の回収・停止時の中断記録を直接呼んで確かめる。
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from datetime import datetime, timezone

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import pytest  # noqa: E402

import _answer_loop as AL  # noqa: E402
from sherpa import chat_run_journal as J  # noqa: E402
from sherpa import chat_turns as CT  # noqa: E402
from sherpa import store  # noqa: E402
from sherpa import turn_runner  # noqa: E402
from sherpa.store import chat_events, chat_runs  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _loop():
    """受付が表に置いた依頼を取り出して実行する回答のワーカーを、このプロセスで動かす。"""
    loop = AL.AnswerLoop().start()
    yield loop
    loop.close()


@pytest.fixture
def conv():
    try:
        store.init_schema()
    except Exception as e:
        pytest.skip(f"DB down: {e}")
    uid = f"u-{uuid.uuid4().hex[:8]}"
    cid = store.create_conversation(user_id=uid, world="v1", title="journal")["id"]
    store.add_message(cid, "user", "調べて")
    yield {"cid": cid, "uid": uid}
    with store._connect() as c:   # 試験が残した実行中の行を、ほかの試験の枠の勘定に残さない
        c.execute("UPDATE chat_turn_runs SET status='interrupted', finished_at=now() "
                  f"WHERE user_id=%s AND {chat_runs.UNFINISHED_SQL}", (uid,))


def _wait_started(*turn_ids: str, timeout: float = 10.0) -> None:
    """取り出されたターンの実行の本体が最初の出来事を出すまで待つ。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if all((got := chat_events.read_after(t, 0)) and got[1] for t in turn_ids):
            return
        time.sleep(0.02)
    raise AssertionError("ターンの実行が始まらなかった")


def _node(i: int, status: str = "done", detail: str = "d") -> dict:
    return {"type": "node", "id": f"n{i}", "kind": "tool", "label": f"道具{i}", "detail": detail,
            "status": status}


def _messages(cid: int) -> list[dict]:
    with store._connect() as c:
        return c.execute("SELECT role, content, answer, trace FROM messages WHERE conversation_id=%s ORDER BY id",
                         (cid,)).fetchall()


def _journal(conv) -> J.RunJournal:
    """受付と同じく予約の行を作り、持ち主の居ない実行中にしてから記録を持つ（行を作るのは受付だけ）。"""
    turn_id = uuid.uuid4().hex
    started = datetime.now(timezone.utc)
    assert chat_runs.reserve_turn(turn_id=turn_id, user_id=conv["uid"], started_at=started,
                                  conversation_id=conv["cid"], scope_paths=None,
                                  max_per_user=99, max_global=999) is None
    with store._connect() as c:
        c.execute("UPDATE chat_turn_runs SET status='running' WHERE turn_id=%s", (turn_id,))
    return J.RunJournal(turn_id=turn_id, conversation_id=conv["cid"], user_id=conv["uid"], started_at=started)


# ===== 1. 実行の記録 =====

def test_run_row_is_running_at_start_and_final_state_at_finish(conv):
    j = _journal(conv)
    assert chat_runs.get_run(j.turn_id)["status"] == "running"
    j.finish("completed")
    row = chat_runs.get_run(j.turn_id)
    assert row["status"] == "completed" and row["finished_at"] is not None and row["progress"] is None


def test_finish_does_not_overwrite_an_already_interrupted_run(conv):
    j = _journal(conv)
    assert chat_runs.mark_interrupted(j.turn_id, "shutdown")
    j.finish("completed")
    assert chat_runs.get_run(j.turn_id)["status"] == "interrupted"


def test_start_turn_records_run_and_thread_end_state(conv):
    done = threading.Event()

    def factory(cid):
        def run(stop_event, emit):
            emit(_node(1))
            done.set()
        return run

    rec = AL.start_turn(uid=conv["uid"], conversation_factory=lambda: conv["cid"], run_fn_factory=factory)
    assert done.wait(5)
    assert AL.wait_done(rec.turn_id)
    assert chat_runs.get_run(rec.turn_id)["status"] == "completed"


def test_start_turn_records_failed_and_stopped(conv):
    def crash_factory(cid):
        def run(stop_event, emit):
            raise RuntimeError("boom")
        return run

    r1 = AL.start_turn(uid=conv["uid"], conversation_factory=lambda: conv["cid"], run_fn_factory=crash_factory)
    assert AL.wait_done(r1.turn_id)
    row = chat_runs.get_run(r1.turn_id)
    assert row["status"] == "failed" and row["end_reason"] == "RuntimeError"

    def stop_factory(cid):
        def run(stop_event, emit):
            stop_event.wait(5)
        return run

    r2 = AL.start_turn(uid=conv["uid"], conversation_factory=lambda: conv["cid"], run_fn_factory=stop_factory)
    CT.stop_turn(r2.turn_id, conv["uid"])
    assert AL.wait_done(r2.turn_id)
    assert chat_runs.get_run(r2.turn_id)["status"] == "stopped"


@pytest.mark.parametrize("status", ["failed", "stopped"])
def test_failed_or_stopped_turn_keeps_progress_seen_since_the_last_save(conv, status):
    """小分けの保存の間（3 秒以内）に失敗・停止で終わっても、それまでの調査の記録を残す。"""
    j = _journal(conv)
    j.observe({"type": "node", **_node(1, detail="直前の記録")})
    j.finish(status, "x")
    row = chat_runs.get_run(j.turn_id)
    assert row["status"] == status
    assert "直前の記録" in str(row["progress"])


def test_failed_turn_keeps_progress_even_if_the_progress_save_fails(conv, monkeypatch):
    """途中経過だけの保存が失敗しても、失敗の状態と同じ書き込みで直前の記録を残す。"""
    j = _journal(conv)
    monkeypatch.setattr(chat_runs, "save_progress", lambda **kw: (_ for _ in ()).throw(RuntimeError("db down")))
    j.observe({"type": "node", **_node(1, detail="保存に失敗した後の記録")})
    j.flush()
    j.finish("failed", "x")
    row = chat_runs.get_run(j.turn_id)
    assert row["status"] == "failed" and "保存に失敗した後の記録" in str(row["progress"])


def test_deleting_conversation_is_refused_while_a_run_is_unfinished_and_deletes_finished_runs_after(conv):
    """実行中の記録がある間は会話を消せず（記録は変わらない）、終わりの状態を書いた後は会話と一緒に終わった記録が消える。"""
    done = _journal(conv)
    done.finish("completed")
    running = _journal(conv)
    with pytest.raises(store.ConversationBusy):
        store.delete_conversation(conv["cid"], user_id=conv["uid"])
    assert chat_runs.get_run(done.turn_id) is not None
    assert chat_runs.get_run(running.turn_id)["conversation_id"] == conv["cid"]
    assert running.finish("completed")
    assert store.delete_conversation(conv["cid"], user_id=conv["uid"])
    assert chat_runs.get_run(done.turn_id) is None
    assert chat_runs.get_run(running.turn_id) is None


# ===== 2. 途中の保存 =====

def test_progress_is_saved_in_small_steps_while_running(conv, monkeypatch):
    monkeypatch.setattr(J, "FLUSH_INTERVAL_SECONDS", 0.0)
    j = _journal(conv)
    j.observe(_node(1))
    j.observe(_node(2))
    nodes = chat_runs.get_run(j.turn_id)["progress"]["nodes"]
    assert [n["id"] for n in nodes] == ["n1", "n2"]
    j.observe(_node(1, detail="更新"))
    nodes = chat_runs.get_run(j.turn_id)["progress"]["nodes"]
    assert len(nodes) == 2 and nodes[0]["detail"] == "更新"


def test_progress_over_budget_drops_oldest_and_records_how_many(conv, monkeypatch):
    monkeypatch.setattr(J, "FLUSH_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(J, "MAX_PROGRESS_BYTES", 2000)
    j = _journal(conv)
    for i in range(30):
        j.observe(_node(i, detail="x" * 200))
    row = chat_runs.get_run(j.turn_id)
    ids = [n["id"] for n in row["progress"]["nodes"]]
    assert ids[-1] == "n29" and "n0" not in ids
    assert row["events_dropped"] == 30 - len(ids) > 0


def test_save_failure_does_not_stop_the_turn_and_is_recorded(conv, monkeypatch):
    monkeypatch.setattr(J, "FLUSH_INTERVAL_SECONDS", 0.0)
    j = _journal(conv)
    real = chat_runs.save_progress

    def broken(**kw):
        raise OSError("disk full")

    monkeypatch.setattr(chat_runs, "save_progress", broken)
    j.observe(_node(1))   # 例外は外へ出ない
    assert j.save_failures == 1
    monkeypatch.setattr(chat_runs, "save_progress", real)
    j.observe(_node(2))
    row = chat_runs.get_run(j.turn_id)
    assert row["save_failures"] == 1 and len(row["progress"]["nodes"]) == 2


# ===== 3. 起動時の回収 =====

def test_recover_marks_running_as_interrupted_and_leaves_partial_trace_with_note(conv, monkeypatch):
    monkeypatch.setattr(J, "FLUSH_INTERVAL_SECONDS", 0.0)
    j = _journal(conv)
    j.observe(_node(1))
    j.observe(_node(2, status="active"))
    # ここでプロセスが消えた: 終わりの記録を書かないまま、起動時の回収を呼ぶ
    assert j.turn_id in J.recover_unfinished()
    row = chat_runs.get_run(j.turn_id)
    assert row["status"] == "interrupted" and row["end_reason"] == "process_exit"
    last = _messages(conv["cid"])[-1]
    assert last["role"] == "assistant"
    assert J.INTERRUPTED_NOTICE in last["content"]
    assert last["answer"]["completion"] == "partial"
    assert {n["id"] for n in last["trace"]} >= {"n1", "n2"}
    # 二度目の起動では何も増えない
    assert j.turn_id not in J.recover_unfinished()
    assert len(_messages(conv["cid"])) == 2


def test_recover_without_progress_still_leaves_note_only(conv):
    j = _journal(conv)
    J.recover_unfinished()
    last = _messages(conv["cid"])[-1]
    assert last["content"] == J.INTERRUPTED_NOTICE and not last["trace"]


def test_recover_does_not_add_note_when_answer_was_already_saved(conv):
    j = _journal(conv)
    store.add_message(conv["cid"], "assistant", "回答済み")
    J.recover_unfinished()
    assert chat_runs.get_run(j.turn_id)["status"] == "interrupted"
    assert [m["role"] for m in _messages(conv["cid"])] == ["user", "assistant"]


# ===== 4. 通常の停止 =====

@pytest.mark.slow
def test_shutdown_waits_for_a_turn_that_stops_and_interrupts_one_that_does_not(conv, monkeypatch):
    monkeypatch.setattr(J, "FLUSH_INTERVAL_SECONDS", 0.0)
    release = threading.Event()

    def obedient(cid):
        def run(stop_event, emit):
            emit(_node(1))
            stop_event.wait(10)
        return run

    def stuck(cid):
        def run(stop_event, emit):
            emit(_node(7, status="active"))
            release.wait(10)
        return run

    r1 = AL.start_turn(uid=conv["uid"], conversation_factory=lambda: conv["cid"], run_fn_factory=obedient)
    cid2 = store.create_conversation(user_id=conv["uid"], world="v1", title="j2")["id"]
    store.add_message(cid2, "user", "q")
    r2 = AL.start_turn(uid=conv["uid"], conversation_factory=lambda: cid2, run_fn_factory=stuck)
    _wait_started(r1.turn_id, r2.turn_id)
    try:
        interrupted = turn_runner.shutdown_turns(wait_seconds=1.0)
    finally:
        release.set()
    assert interrupted == [r2.turn_id]
    assert chat_runs.get_run(r1.turn_id)["status"] == "stopped"
    assert chat_runs.get_run(r2.turn_id)["status"] == "interrupted"
    last = _messages(cid2)[-1]
    assert J.INTERRUPTED_NOTICE in last["content"] and {n["id"] for n in last["trace"]} == {"n7"}
    assert AL.wait_done(r2.turn_id)
    assert chat_runs.get_run(r2.turn_id)["status"] == "interrupted"   # 遅れて終わっても書き換えない


def test_shutdown_keeps_the_in_memory_progress_even_if_progress_saves_failed(conv, monkeypatch):
    """途中経過の保存が失敗していても、停止時の中断は手元の途中経過を会話と記録に残す。"""
    monkeypatch.setattr(J, "FLUSH_INTERVAL_SECONDS", 0.0)
    real_save = chat_runs.save_progress

    def save_fails_once_there_are_nodes(**kw):     # 開始の行は作れ、途中経過の保存だけが失敗する
        if kw.get("nodes"):
            raise RuntimeError("db down")
        return real_save(**kw)
    monkeypatch.setattr(chat_runs, "save_progress", save_fails_once_there_are_nodes)
    release = threading.Event()

    def stuck(cid):
        def run(stop_event, emit):
            emit(_node(9, status="active", detail="手元だけの記録"))
            release.wait(10)
        return run

    r = AL.start_turn(uid=conv["uid"], conversation_factory=lambda: conv["cid"], run_fn_factory=stuck)
    _wait_started(r.turn_id)
    try:
        assert turn_runner.shutdown_turns(wait_seconds=0.5) == [r.turn_id]
    finally:
        release.set()
    row = chat_runs.get_run(r.turn_id)
    assert row["status"] == "interrupted" and "手元だけの記録" in str(row["progress"])
    assert {n["id"] for n in _messages(conv["cid"])[-1]["trace"]} == {"n9"}
    assert AL.wait_done(r.turn_id)


def test_shutdown_marks_only_turns_the_user_had_not_stopped(monkeypatch):
    """通常の停止は、利用者がまだ止めていないターンの合図にだけ「サービスの停止」の印を付ける。"""
    monkeypatch.setattr(chat_runs, "get_run", lambda turn_id: None)
    running, user_stopped = turn_runner.StopEvent(), turn_runner.StopEvent()
    user_stopped.set()
    runs = {"t-run": turn_runner._LocalRun(stop_event=running, journal=None, owner="w"),
            "t-user": turn_runner._LocalRun(stop_event=user_stopped, journal=None, owner="w")}
    monkeypatch.setattr(turn_runner, "_LOCAL", runs)
    monkeypatch.setattr(turn_runner, "_rewrite_pending", lambda: None)
    turn_runner.shutdown_turns(wait_seconds=0.0, owner="w")
    assert running.is_set() and running.by_shutdown is True
    assert user_stopped.is_set() and user_stopped.by_shutdown is False
