"""回答の依頼を表に置いて取り出す形（`chat_turns.start_turn`・`store.chat_runs`・`answer_worker`・回収）の試験（実 Postgres・down なら skip）。"""
from __future__ import annotations

import os
import threading
import uuid
from datetime import datetime, timezone

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import psycopg  # noqa: E402
import pytest  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

import _answer_loop as AL  # noqa: E402
from sherpa import answer_worker  # noqa: E402
from sherpa import chat_run_journal as J  # noqa: E402
from sherpa import chat_turns as CT  # noqa: E402
from sherpa import store  # noqa: E402
from sherpa import turn_runner  # noqa: E402
from sherpa.store import chat_runs  # noqa: E402
from sherpa.store import workers as store_workers  # noqa: E402
from sherpa.store.db import _dsn  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _loop():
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


def _uid() -> str:
    return f"u-{uuid.uuid4().hex[:8]}"


def _conv(uid: str) -> int:
    return store.create_conversation(user_id=uid, world="v1", title="worker")["id"]


def _version() -> str:
    """このプロセスの回答のワーカーが拾わない版（試験の中だけの値）。"""
    return f"test-{uuid.uuid4().hex[:8]}"


def _published(uid: str, cid: int | None, version: str, request: dict | None = None) -> str:
    """受付と同じ手順で、版 `version` の公開済みの `queued` の行を作る。"""
    turn_id = uuid.uuid4().hex
    assert chat_runs.reserve_turn(turn_id=turn_id, user_id=uid, started_at=datetime.now(timezone.utc),
                                  conversation_id=cid, scope_paths=None, max_per_user=99, max_global=999) is None
    if cid is not None:
        chat_runs.publish_turn(turn_id, cid, request or {"uid": uid, "message": "質問"}, version)
    return turn_id


def _age(other, turn_id: str, seconds: float) -> None:
    other.execute("UPDATE chat_turn_runs SET started_at = now() - make_interval(secs => %s) WHERE turn_id=%s",
                  (seconds, turn_id))


def _finish_all(other, uid: str) -> None:
    other.execute(f"UPDATE chat_turn_runs SET status='interrupted', finished_at=now() WHERE user_id=%s "
                  f"AND {chat_runs.UNFINISHED_SQL}", (uid,))


def _messages(cid: int) -> list[dict]:
    with store._connect() as c:
        return c.execute("SELECT role, content, answer FROM messages WHERE conversation_id=%s ORDER BY id",
                         (cid,)).fetchall()


# ===== 受付の数え =====

def test_queued_turns_count_for_user_global_and_conversation_limits(db, other, monkeypatch):
    """取り出されていない `queued` の行も、利用者の上限・全体の上限・同じ会話の重なりに数える。"""
    uid = _uid()
    cid = _conv(uid)
    tid = _published(uid, cid, _version())
    try:
        assert chat_runs.get_run(tid)["status"] == "queued"
        monkeypatch.setattr(CT, "effective_limits", lambda: (1, 100))
        with pytest.raises(CT.TurnLimitError) as ei:
            CT.start_turn(uid=uid, conversation_factory=lambda: cid, request={"uid": uid}, known_conversation_id=cid)
        assert ei.value.scope == "conversation"
        with pytest.raises(CT.TurnLimitError) as ei:
            CT.start_turn(uid=uid, conversation_factory=lambda: _conv(uid), request={"uid": uid})
        assert ei.value.scope == "user"
        monkeypatch.setattr(CT, "effective_limits", lambda: (5, chat_runs.count_unfinished()))
        with pytest.raises(CT.TurnLimitError) as ei:
            CT.start_turn(uid=_uid(), conversation_factory=lambda: 1, request={})
        assert ei.value.scope == "global"
    finally:
        _finish_all(other, uid)


# ===== 取り出し =====

def test_two_concurrent_claims_never_take_the_same_turn(db, other):
    uid = _uid()
    version = _version()
    tids = {_published(uid, _conv(uid), version) for _ in range(12)}
    barrier = threading.Barrier(2)
    got: dict = {}

    def _claim(name):
        barrier.wait(5)
        got[name] = [r["turn_id"] for r in chat_runs.claim_turns(name, version)]

    threads = [threading.Thread(target=_claim, args=(n,)) for n in ("w-a", "w-b")]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert not set(got["w-a"]) & set(got["w-b"])
        assert set(got["w-a"]) | set(got["w-b"]) == tids
        rows = other.execute("SELECT turn_id, claimed_by FROM chat_turn_runs WHERE turn_id = ANY(%s)",
                             (list(tids),)).fetchall()
        assert {r["turn_id"]: r["claimed_by"] for r in rows} == {
            **{t: "w-a" for t in got["w-a"]}, **{t: "w-b" for t in got["w-b"]}}
    finally:
        _finish_all(other, uid)


def test_claim_skips_other_versions_and_unpublished_reservations(db, other):
    uid = _uid()
    mine, theirs = _version(), _version()
    wanted = _published(uid, _conv(uid), mine)
    other_version = _published(uid, _conv(uid), theirs)
    reservation = _published(uid, None, mine)
    try:
        assert [r["turn_id"] for r in chat_runs.claim_turns("w-x", mine)] == [wanted]
        assert chat_runs.get_run(other_version)["status"] == "queued"
        assert chat_runs.get_run(reservation)["status"] == "queued"
    finally:
        _finish_all(other, uid)


def test_stop_requested_while_queued_starts_stopped_and_ends_stopped(db, other, monkeypatch):
    """`queued` の間に止める依頼を書くと、取り出したときに止める合図を立てた状態で始まり、止まった状態で終わる。"""
    uid = _uid()
    cid = _conv(uid)
    version = _version()
    seen: dict = {}

    def run(stop_event, emit):
        seen["stopped_at_start"] = stop_event.is_set()

    token = uuid.uuid4().hex
    AL._install()
    with AL._LOCK:
        AL._FACTORIES[token] = lambda c: run
    tid = _published(uid, cid, version, {AL._MARK: token, "uid": uid, "world": "v1"})
    monkeypatch.setattr(CT, "STOP_ACK_WAIT_SECONDS", 0.0)
    assert CT.stop_turn(tid, uid) is True
    rows = chat_runs.claim_turns("w-stop", version)
    assert [r["turn_id"] for r in rows] == [tid]
    answer_worker._launch(rows[0], "w-stop")
    assert AL.wait_done(tid)
    assert seen == {"stopped_at_start": True}
    assert AL.status(tid) == "stopped"
    assert chat_runs.stop_settled(tid)


def test_finished_turn_has_no_request_left(db, other):
    """終わった行に依頼の中身（質問文）が残らない。"""
    uid = _uid()
    t = AL.start_turn(uid=uid, conversation_factory=lambda: _conv(uid), run_fn_factory=lambda c: (lambda s, e: None))
    assert AL.wait_done(t.turn_id)
    row = other.execute("SELECT status, request FROM chat_turn_runs WHERE turn_id=%s", (t.turn_id,)).fetchone()
    assert row == {"status": "completed", "request": None}


# ===== 回収 =====

def test_recover_interrupts_only_runs_whose_owner_is_dead(db, other):
    uid = _uid()
    live_id = f"answer:test-live:{uuid.uuid4().hex[:6]}"
    dead_id = f"answer:test-dead:{uuid.uuid4().hex[:6]}"
    version = _version()
    cid_live, cid_dead = _conv(uid), _conv(uid)
    live, dead = _published(uid, cid_live, version), _published(uid, cid_dead, version)
    chat_runs.claim_turns(live_id, version)
    other.execute("UPDATE chat_turn_runs SET claimed_by=%s WHERE turn_id=%s", (dead_id, dead))
    holder = store_workers.hold_liveness_lock(live_id)
    try:
        assert dead in J.recover_unfinished()
        assert chat_runs.get_run(live)["status"] == "running"
        run = chat_runs.get_run(dead)
        assert (run["status"], run["end_reason"]) == ("interrupted", "process_exit")
        assert J.INTERRUPTED_NOTICE in _messages(cid_dead)[-1]["content"]
        assert _messages(cid_live) == []
    finally:
        holder.close()
        _finish_all(other, uid)


def test_concurrent_recoveries_leave_a_single_note(db, other):
    uid = _uid()
    cid = _conv(uid)
    tid = _published(uid, cid, _version())
    other.execute("UPDATE chat_turn_runs SET status='running', claimed_by=%s WHERE turn_id=%s",
                  (f"answer:test-gone:{uuid.uuid4().hex[:6]}", tid))
    barrier = threading.Barrier(2)

    def _recover():
        barrier.wait(5)
        J.recover_unfinished()

    threads = [threading.Thread(target=_recover) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert chat_runs.get_run(tid)["status"] == "interrupted"
    assert [m["role"] for m in _messages(cid)] == ["assistant"]


def test_recover_interrupts_published_turn_left_unclaimed_with_question_and_note(db, other):
    """公開済みのまま取り出されない `queued` の行は、同じ版の生きている回答のワーカーが居なければ、質問と注記を会話に残して中断になる。"""
    uid = _uid()
    cid = _conv(uid)
    tid = _published(uid, cid, _version(), {"uid": uid, "message": "取り出されなかった質問", "personal": False})
    _age(other, tid, J.QUEUED_ORPHAN_SECONDS + 1)
    assert tid in J.recover_unfinished()
    run = other.execute("SELECT status, end_reason, request FROM chat_turn_runs WHERE turn_id=%s", (tid,)).fetchone()
    assert run == {"status": "interrupted", "end_reason": "no_worker", "request": None}
    msgs = _messages(cid)
    assert [(m["role"], m["content"]) for m in msgs][0] == ("user", "取り出されなかった質問")
    assert [m["role"] for m in msgs] == ["user", "assistant"] and J.INTERRUPTED_NOTICE in msgs[1]["content"]


def test_recover_keeps_unclaimed_turn_while_a_live_worker_of_its_version_exists(db, other):
    uid = _uid()
    cid = _conv(uid)
    version = _version()
    worker_id = f"answer:test-same:{uuid.uuid4().hex[:6]}"
    tid = _published(uid, cid, version)
    _age(other, tid, J.QUEUED_ORPHAN_SECONDS + 1)
    holder = store_workers.hold_liveness_lock(worker_id)
    store_workers.beat(worker_id, role="answer", app_version=version, state="idle")
    try:
        assert tid not in J.recover_unfinished()
        assert chat_runs.get_run(tid)["status"] == "queued" and _messages(cid) == []
    finally:
        holder.close()
        _finish_all(other, uid)


def test_recover_drops_old_reservations_only(db, other):
    uid = _uid()
    old, fresh = _published(uid, None, _version()), _published(uid, None, _version())
    _age(other, old, J.RESERVATION_STALE_SECONDS + 1)
    try:
        assert old in J.recover_unfinished()
        assert chat_runs.get_run(old) is None
        assert chat_runs.get_run(fresh)["status"] == "queued"
    finally:
        chat_runs.cancel_reservation(fresh)


# ===== 周期の回収 =====

def test_loop_recovers_rows_that_were_under_the_thresholds_at_its_start(db, other, monkeypatch):
    """ループの起動の時点でしきい値に届いていなかった予約と、版の違う公開済みの `queued` も、ループが動いている間に回収される。"""
    uid = _uid()
    cid = _conv(uid)
    reservation = _published(uid, None, _version())
    orphan = _published(uid, cid, _version(), {"uid": uid, "message": "版の違う依頼", "personal": False})
    monkeypatch.setattr(J, "RECOVER_INTERVAL_SECONDS", 0.05, raising=False)
    loop = AL.AnswerLoop().start()
    try:
        probe_uid = _uid()
        probe = AL.start_turn(uid=probe_uid, conversation_factory=lambda: _conv(probe_uid),
                              run_fn_factory=lambda c: (lambda s, e: None))
        assert AL.wait_done(probe.turn_id)   # 起動の回収を終えて取り出しに入っている
        _age(other, reservation, J.RESERVATION_STALE_SECONDS + 1)
        _age(other, orphan, J.QUEUED_ORPHAN_SECONDS + 1)
        assert AL._until(lambda: chat_runs.get_run(reservation) is None
                         and AL.status(orphan) == "interrupted", 5), "動いている間に回収されない"
    finally:
        loop.close()
        _finish_all(other, uid)


def test_periodic_recovery_opens_no_dedicated_connection_when_nothing_to_recover(db, other, monkeypatch):
    uid = _uid()
    J.recover_unfinished()
    assert not J.recovery_needed()
    opened: list = []
    real_connect = psycopg.connect

    def _counting(*a, **k):
        opened.append(1)
        return real_connect(*a, **k)
    monkeypatch.setattr(psycopg, "connect", _counting)
    assert J.recover_if_needed() == []
    assert opened == []
    tid = _published(uid, None, _version())
    _age(other, tid, J.RESERVATION_STALE_SECONDS + 1)
    assert J.recover_if_needed() == [tid]
    assert opened, "回収の対象があるのに回収が走らない"


def test_reception_fails_when_reservation_vanished_before_publishing(db, other):
    """会話を作っている間に予約の行が消えていたら（回収が古い予約として消した）、受付は失敗し、番号を返さない。"""
    uid = _uid()
    cid = _conv(uid)

    def _slow_conversation():
        other.execute("DELETE FROM chat_turn_runs WHERE user_id=%s AND request IS NULL", (uid,))
        return cid

    with pytest.raises(Exception):
        CT.start_turn(uid=uid, conversation_factory=_slow_conversation, request={"uid": uid})
    assert other.execute("SELECT count(*) AS n FROM chat_turn_runs WHERE user_id=%s", (uid,)).fetchone()["n"] == 0


# ===== プロキシを通さない宛先 =====

def test_turn_sees_ollama_host_saved_by_another_process_in_no_proxy(db, monkeypatch):
    """全体設定の Ollama の接続先を、別のプロセス（API）が保存した後に取り出したターンは、その新しいホストをプロキシの例外に持って始まる。"""
    import os

    from sherpa import proxy_bypass
    monkeypatch.setenv("NO_PROXY", os.environ.get("NO_PROXY", ""))
    monkeypatch.setenv("no_proxy", os.environ.get("no_proxy", ""))
    monkeypatch.setattr(proxy_bypass, "_base_existing", None)
    host = f"ollama-{uuid.uuid4().hex[:8]}.example.internal"
    # 別のプロセスが保存した後の全体設定（このプロセスでは保存の処理が走らず、プロキシの例外は作り直されない）
    monkeypatch.setattr(store, "get_system_settings", lambda **kw: {"ollama_url": f"http://{host}:11434"})
    seen: dict = {}

    def run(stop_event, emit):
        seen["no_proxy"] = os.environ.get("NO_PROXY", "")

    uid = _uid()
    t = AL.start_turn(uid=uid, conversation_factory=lambda: _conv(uid), run_fn_factory=lambda c: run)
    assert AL.wait_done(t.turn_id)
    assert host in seen["no_proxy"].split(",")


def test_job_dispatch_loop_claims_with_the_owner_given_at_start_and_stops(monkeypatch):
    """製品の外部ジョブの取り出しのループ（`start` → `_run_loop` → `dispatch_cycle`）は、`start` に渡した持ち主で取り出し、止めると終わる。"""
    import time

    from sherpa import codex_jobs_worker as JW
    owners: list = []
    called = threading.Event()

    def claim(max_global, *, owner):
        owners.append(owner)
        called.set()
        return []

    monkeypatch.setattr(JW, "_run_loop", AL.REAL_JOB_LOOP)
    monkeypatch.setattr(JW.store_jobs, "claim_queued_jobs_within", claim)
    monkeypatch.setattr(JW, "_max_global", lambda: 1)
    monkeypatch.setattr(JW, "_owner", None)
    JW.start("answer-test-owner")
    thread = JW._dispatcher_thread
    try:
        assert called.wait(5)
    finally:
        JW.stop_dispatch()
        left = JW.wait_jobs(time.monotonic() + 5)
    assert owners[0] == "answer-test-owner"
    assert left == [] and not thread.is_alive()


@pytest.mark.slow
def test_turns_whose_claim_reply_was_lost_after_commit_are_still_run(db, other, monkeypatch):
    """取り出しが DB で確定した後に応答を失っても、その回で取った行は後の回で起動され、実行中のまま残らない。"""
    from sherpa import app_version
    uid = _uid()
    version = _version()
    monkeypatch.setattr(app_version, "current", lambda: version)
    worker_id = answer_worker.new_worker_id()
    real_claim = chat_runs.claim_turns
    lost: list = []

    def claim_losing_first_reply(wid, ver):
        rows = real_claim(wid, ver)
        if wid == worker_id and rows and not lost:
            lost.extend(r["turn_id"] for r in rows)
            raise psycopg.OperationalError("server closed the connection unexpectedly")
        return rows

    monkeypatch.setattr(chat_runs, "claim_turns", claim_losing_first_reply)
    ran = threading.Event()
    token = uuid.uuid4().hex
    AL._install()
    with AL._LOCK:
        AL._FACTORIES[token] = lambda c: (lambda stop_event, emit: ran.set())
    stop = threading.Event()
    t = threading.Thread(target=answer_worker.run, args=(stop,), kwargs={"worker_id": worker_id}, daemon=True)
    try:
        t.start()
        assert AL.wait_live(worker_id=worker_id)
        tid = _published(uid, _conv(uid), version, {AL._MARK: token, "uid": uid, "world": "v1"})
        assert AL._until(lambda: bool(lost)), "応答の喪失を注入できていない"
        assert lost == [tid]
        assert AL.wait_done(tid), f"取り出した行が起動されないまま残った: {AL.status(tid)}"
        assert ran.is_set() and AL.status(tid) == "completed"
    finally:
        stop.set()
        t.join(15)
        _finish_all(other, uid)


# ===== 生死の lock を失ったとき =====

@pytest.mark.slow
def test_run_that_loses_its_liveness_connection_stops_its_turn_and_reports_the_loss(db, other, monkeypatch):
    """生死の lock の接続を DB の側から切ると、心拍の間隔のうちにターンに止める合図が立ち、取り出しが止まり、`run` が True を返す。"""
    from sherpa import app_version
    uid = _uid()
    version = _version()
    monkeypatch.setattr(answer_worker, "BEAT_SECONDS", 0.2)
    monkeypatch.setattr(app_version, "current", lambda: version)
    started, stopped = threading.Event(), threading.Event()

    def run_fn(stop_event, emit):
        started.set()
        if stop_event.wait(10):
            stopped.set()

    token = uuid.uuid4().hex
    AL._install()
    with AL._LOCK:
        AL._FACTORIES[token] = lambda c: run_fn
    worker_id = answer_worker.new_worker_id()
    result: dict = {}
    t = threading.Thread(target=lambda: result.update(lost=answer_worker.run(threading.Event(), worker_id=worker_id)),
                         daemon=True)
    try:
        t.start()
        assert AL.wait_live(worker_id=worker_id)
        tid = _published(uid, _conv(uid), version, {AL._MARK: token, "uid": uid, "world": "v1"})
        assert started.wait(10), "取り出されなかった"
        assert AL.drop_liveness_connection(worker_id) == 1
        t.join(15)
        assert not t.is_alive() and result == {"lost": True}
        assert stopped.is_set()
        assert AL.status(tid) in ("stopped", "interrupted")
        later = _published(uid, _conv(uid), version)
        assert chat_runs.get_run(later)["status"] == "queued", "失った後も取り出した"
    finally:
        _finish_all(other, uid)


def test_worker_side_save_after_another_process_interrupted_the_turn_adds_nothing(db, other):
    """ほかのプロセスの回収が先に中断にしたターンは、ワーカーの側が回答を保存しようとしても会話に回答が増えず、状態は中断のまま。"""
    uid = _uid()
    cid = _conv(uid)
    release = threading.Event()
    outcome: list = []

    def run(stop, emit):
        release.wait(10)
        try:
            store.add_message(cid, "assistant", "後から来た回答")
            outcome.append("saved")
        except chat_runs.TurnNotOwned:
            outcome.append("refused")
            raise

    t = AL.start_turn(uid=uid, conversation_factory=lambda: cid, run_fn_factory=lambda c: run)
    assert AL._until(lambda: AL.status(t.turn_id) == "running")
    assert J.interrupt_run(chat_runs.get_run(t.turn_id), "process_exit")
    release.set()
    assert AL._until(lambda: outcome and t.turn_id not in turn_runner._LOCAL)
    assert outcome == ["refused"]
    msgs = _messages(cid)
    assert len(msgs) == 1 and J.INTERRUPTED_NOTICE in msgs[0]["content"]
    run_row = chat_runs.get_run(t.turn_id)
    assert (run_row["status"], run_row["end_reason"]) == ("interrupted", "process_exit")


def test_personal_only_does_not_scan_unavailable_shared_root(monkeypatch):
    from sherpa.publication import state

    calls = []
    monkeypatch.setattr(state, "read", lambda world: None)
    monkeypatch.setattr(store, "get_world_status_row", lambda world: {"last_sig": "signed"})
    monkeypatch.setattr(state, "ensure", lambda world: pytest.fail("共有資料の照合"))
    monkeypatch.setattr(answer_worker.chat_run, "run_fn_factory_from_request",
                        lambda request: lambda cid: lambda stop, emit: calls.append(cid))
    request = {"world": "test", "personal": True, "scope_all": False, "scope_paths": []}
    answer_worker._run_turn({"request": request, "conversation_ref": 5, "user_id": 1})(None, None)
    assert calls == [5]
