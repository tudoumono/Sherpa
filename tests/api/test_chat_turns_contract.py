"""チャットのターン（`/chat/turns`）の外から見える動きを固定する試験。

見るのは HTTP の応答・SSE の出来事・DB の行だけ。偽のモデルは PATH の先頭に置いた偽の `codex`
（外部のプロセス）。待つ・進むの合図は偽のモデルの側で受け渡す。
プロセスの中の名前は読まない・差し替えない。
思考の段の間隔は `tests/api/conftest.py` の自動の fixture がプロセスの中で 0 にしている。別のプロセスで流す段では、
間隔を外から 0 にできる口が本体の側に要る。
"""
from __future__ import annotations

import json
import os
import stat
import threading
import time
import uuid
from pathlib import Path

import pytest
from _world_setup import TEST_WORLD_ID, ensure_v1
from fastapi.testclient import TestClient

from psycopg.types.json import Json

from sherpa.api import app
from sherpa.store.db import _connect

V = TEST_WORLD_ID
QUESTION = "税計算の仕様を教えて"
ANSWER = "税計算は四捨五入で行います。"
THREAD_ID = "thread-contract-0001"
CLARIFY_MSG = "税率を変えたら夜間バッチが落ちる？"
BUSY_USER = "実行中の回答が終わってからもう一度お試しください。"
BUSY_CONVERSATION = "この会話の別の回答を実行中です。終わってからもう一度お試しください。"

_FAKE_CODEX = r'''#!/usr/bin/env python3
import json, os, pathlib, sys, time
sig = pathlib.Path(r"__SIG__")
if sys.argv[1:] and sys.argv[-1] == "-":
    sys.stdin.read()
hold = (sig / "hold").read_text() if (sig / "hold").exists() else ""
def emit(obj):
    print(json.dumps(obj, ensure_ascii=False))
    sys.stdout.flush()
def wait_release():
    (sig / f"reached-{os.getpid()}").write_text("1")
    deadline = time.time() + 30
    while not (sig / "release").exists() and time.time() < deadline:
        time.sleep(0.02)
emit({"type": "thread.started", "thread_id": "__THREAD__"})
emit({"type": "item.completed", "item": {"id": "c1", "type": "command_execution",
      "command": "rg 税計算", "aggregated_output": "", "exit_code": 0, "status": "completed"}})
if hold == "before":
    wait_release()
emit({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "__ANSWER__"}})
if hold == "after":
    wait_release()
emit({"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 0,
      "output_tokens": 5, "reasoning_output_tokens": 0}})
'''

# 完走したターンの出来事の並び（種類と node の id・状態）。
_COMPLETED_SEQUENCE = [
    ("trace_meta", None, None),
    ("node", "understand", "active"), ("node", "understand", "done"),
    ("node", "intent", "active"), ("node", "intent", "done"),
    ("node", "codex", "active"), ("node", "cx-c1", "done"), ("node", "codex", "done"),
    ("answer_delta", None, None),
    ("answer", None, None),
]


class FakeCodex:
    """偽の codex。`hold()` の後に起動した回は途中で待ち、`release()` で進む。"""

    def __init__(self, tmp_path: Path, monkeypatch):
        self.sig = tmp_path / "codex-signal"
        self.sig.mkdir()
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        exe = bin_dir / "codex"
        exe.write_text(_FAKE_CODEX.replace("__SIG__", str(self.sig))
                       .replace("__THREAD__", THREAD_ID).replace("__ANSWER__", ANSWER))
        exe.chmod(exe.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        monkeypatch.setenv("SHERPA_CODEX_OUTPUT_SCHEMA", "0")

    def hold(self, where: str = "before") -> None:
        """以後の起動を、回答の本文の前（before）か後（after）で待たせる。"""
        (self.sig / "hold").write_text(where)

    def release(self) -> None:
        (self.sig / "release").write_text("1")

    def wait_reached(self, n: int = 1, timeout: float = 10.0) -> None:
        _until(lambda: len(list(self.sig.glob("reached-*"))) >= n, timeout,
               f"偽の codex が {n} 本、待ちの所まで来なかった")


def _until(cond, timeout: float, what: str):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        got = cond()
        if got:
            return got
        time.sleep(0.02)
    raise AssertionError(what)


@pytest.fixture
def codex(tmp_path, monkeypatch):
    return FakeCodex(tmp_path, monkeypatch)


@pytest.fixture
def login(codex, user_factory):
    """Codex を頭脳にした利用者でログインした client を返す。後片付けで偽の codex を進め、ターンが終わるまで待つ。"""
    ensure_v1()
    clients: list[TestClient] = []

    def _login(role: str = "user") -> TestClient:
        uid = f"turnct{uuid.uuid4().hex[:10]}"
        pw = f"Pw-{uid}"
        user_factory(uid, pw, role=role)
        c = TestClient(app)
        assert c.post("/auth/login", json={"username": uid, "password": pw}).status_code == 200
        assert c.put("/settings", json={"agent": "codex", "codex_model_provider": "openai"}).status_code == 200
        c.uid = uid
        clients.append(c)
        return c

    yield _login
    codex.release()
    for c in clients:
        _until(lambda c=c: not _running(c), 20, "試験の後もターンが実行中のまま残った")


def _post(c: TestClient, **over):
    return c.post("/chat/turns", json={"message": QUESTION, "world": V, "scope_all": True, **over})


def _start(c: TestClient, **over) -> tuple[str, int]:
    r = _post(c, **over)
    assert r.status_code == 200, r.text
    return r.json()["turn_id"], r.json()["conversation_id"]


STREAM_DEADLINE_SECONDS = 30.0


def _events(c: TestClient, turn_id: str, cursor: int = 0) -> list[dict]:
    """ターンが終わるまで stream を読み、出来事の列を返す。期限までに終わらなければ落とす。"""
    got: dict = {}

    def _read():
        try:
            got["resp"] = c.get(f"/chat/turns/{turn_id}/stream", params={"cursor": cursor})
        except BaseException as e:  # noqa: BLE001
            got["error"] = e

    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    reader.join(STREAM_DEADLINE_SECONDS)
    if reader.is_alive():
        raise AssertionError(f"stream が {STREAM_DEADLINE_SECONDS} 秒で終わらなかった: turn_id={turn_id}")
    if "error" in got:
        raise got["error"]
    r = got["resp"]
    assert r.status_code == 200, r.text
    return [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]


def _shape(events: list[dict]) -> list[tuple]:
    return [(e["type"], e.get("id"), e.get("status")) for e in events]


def _running(c: TestClient) -> list[dict]:
    r = c.get("/chat/turns/running")
    assert r.status_code == 200, r.text
    return r.json()["turns"]


def _run_row(turn_id: str) -> dict | None:
    with _connect() as db:
        return db.execute("SELECT turn_id, conversation_id, user_id, status, finished_at, progress, end_reason "
                          "FROM chat_turn_runs WHERE turn_id=%s", (turn_id,)).fetchone()


def _finished_run(turn_id: str, timeout: float = 15.0) -> dict:
    return _until(lambda: (r := _run_row(turn_id)) and r["status"] != "running" and r,
                  timeout, f"実行の記録が終わりの状態にならなかった: {_run_row(turn_id)}")


def _conversation(cid: int) -> dict:
    with _connect() as db:
        conv = db.execute("SELECT id, user_id, codex_session_id FROM conversations WHERE id=%s", (cid,)).fetchone()
        msgs = db.execute("SELECT id, role, content, lens, trace, answer FROM messages "
                          "WHERE conversation_id=%s ORDER BY id", (cid,)).fetchall()
    return {**conv, "messages": msgs}


def _conversation_count(uid: str) -> int:
    with _connect() as db:
        return db.execute("SELECT count(*) AS n FROM conversations WHERE user_id=%s", (uid,)).fetchone()["n"]


def _turn_audits(cid: int) -> list[dict]:
    with _connect() as db:
        return db.execute("SELECT actor_user_id, outcome, detail FROM audit_log "
                          "WHERE action='chat.turn' AND resource_id=%s ORDER BY id", (f"conv:{cid}",)).fetchall()


# ===== 受付から終わりまで =====

def test_turn_events_and_saved_records_from_start_to_finish(codex, login):
    """出来事の並びと最後の回答、終わった後の会話・調査の記録・session_id・監査・実行の記録。"""
    c = login()
    tid, cid = _start(c)
    events = _events(c, tid)
    assert _shape(events) == _COMPLETED_SEQUENCE
    assert events[-2]["text"] == ANSWER
    ans = events[-1]
    assert ans["conversation_id"] == cid and ans["message"]["content"] == ANSWER

    conv = _conversation(cid)
    assert conv["user_id"] == c.uid and conv["codex_session_id"] == THREAD_ID
    assert [(m["role"], m["content"]) for m in conv["messages"]] == [("user", QUESTION), ("assistant", ANSWER)]
    assistant = conv["messages"][1]
    assert assistant["id"] == ans["message"]["id"]
    assert assistant["answer"]["completion"] == ans["message"]["answer"]["completion"]
    assert [n["id"] for n in assistant["trace"]] == ["understand", "intent", "codex", "cx-c1"]
    assert assistant["trace"] == ans["message"]["trace"]

    audits = _turn_audits(cid)
    assert len(audits) == 1 and audits[0]["actor_user_id"] == c.uid
    assert audits[0]["detail"]["message_id_assistant"] == assistant["id"]
    assert audits[0]["detail"]["stopped"] is False

    run = _finished_run(tid)
    assert (run["status"], run["conversation_id"], run["user_id"]) == ("completed", cid, c.uid)
    assert run["finished_at"] is not None and run["progress"] is None


# ===== 読み直し・実行中の一覧 =====

def test_running_list_and_reread_after_finish(codex, login):
    """実行中の一覧には実行中のターンだけが出て、終わると消える。終わった後に読み直すと同じ並びが返り、
    途中の cursor ではその続きだけが返る。"""
    c = login()
    codex.hold()
    tid, cid = _start(c)
    codex.wait_reached()
    running = _running(c)
    assert [(t["turn_id"], t["conversation_id"], t["scope_paths"]) for t in running] == [(tid, cid, [])]
    assert running[0]["started_at"]

    codex.release()
    full = _events(c, tid)
    assert _shape(full) == _COMPLETED_SEQUENCE
    assert _running(c) == []
    assert _events(c, tid) == full
    assert _events(c, tid, cursor=5) == full[5:]
    assert _events(c, tid, cursor=len(full)) == []


# ===== 止める =====

@pytest.mark.parametrize("where", ["before", "after"])
def test_stop_running_turn_then_stop_again(codex, login, where):
    """Codex の実行中に止めると、途中までの回答が「停止」として 1 件残り、出来事は answer で終わる。記録は stopped・監査は stopped。
    終わったターンをもう一度止めると {"ok": false}。"""
    c = login()
    codex.hold(where)
    tid, cid = _start(c)
    codex.wait_reached()

    r = c.post(f"/chat/turns/{tid}/stop")
    assert (r.status_code, r.json()) == (200, {"ok": True})
    events = _events(c, tid)
    types = [e["type"] for e in events]
    assert types[-1] == "answer" and types.count("answer") == 1, types
    assert "stopped" not in types

    conv = _conversation(cid)
    assert [m["role"] for m in conv["messages"]] == ["user", "assistant"]
    assistant = conv["messages"][1]
    assert assistant["id"] == events[-1]["message"]["id"]
    assert assistant["answer"]["completion"] == "stopped"
    assert assistant["answer"]["stop_kind"] == "stopped_by_user"
    assert "stopped" in [n["kind"] for n in assistant["answer"]["notices"]]
    assert (ANSWER in assistant["content"]) is (where == "after")

    assert _finished_run(tid)["status"] == "stopped"
    audits = _turn_audits(cid)
    assert len(audits) == 1 and audits[0]["detail"]["stopped"] is True
    assert audits[0]["detail"]["message_id_assistant"] == assistant["id"]
    assert _running(c) == []

    r = c.post(f"/chat/turns/{tid}/stop")
    assert (r.status_code, r.json()) == (200, {"ok": False})
    assert _finished_run(tid)["status"] == "stopped"


# ===== 断られる場合 =====

def test_per_user_limit_rejects_with_429_without_creating_conversation(codex, login):
    """1 人あたりの上限（既定 2）に達した利用者の受付は 429。会話は作られず、ほかの利用者は受け付ける。"""
    a, b = login(), login()
    codex.hold()
    _start(a)
    _start(a)
    codex.wait_reached(2)
    before = _conversation_count(a.uid)

    r = _post(a, message="上限を超える依頼")
    assert (r.status_code, r.json()["detail"]) == (429, BUSY_USER)
    assert _conversation_count(a.uid) == before
    _start(b)
    codex.wait_reached(3)
    assert len(_running(a)) == 2 and len(_running(b)) == 1


@pytest.mark.slow
def test_global_limit_rejects_with_429(codex, login):
    """全体の上限に達すると、まだ 1 本も動かしていない利用者の受付も 429。上限は管理画面の設定に従う。"""
    admin = login("admin")
    others = len(admin.get("/chat/turns/running", params={"all": "true"}).json()["turns"])
    a, b, c = login(), login(), login()
    try:
        r = admin.put("/admin/settings", json={"chat_max_turns_global": others + 2})
        assert r.status_code == 200, r.text
        codex.hold()
        _start(a)
        _start(b)
        codex.wait_reached(2)
        before = _conversation_count(c.uid)
        r = _post(c, message="全体の上限を超える依頼")
        assert (r.status_code, r.json()["detail"]) == (429, BUSY_USER)
        assert _conversation_count(c.uid) == before
    finally:
        assert admin.put("/admin/settings", json={"chat_max_turns_global": None}).status_code == 200


def test_same_conversation_rejects_while_unfinished_and_accepts_after(codex, login):
    """同じ会話に未完了のターンがあると、続きの受付は 429（会話用の文言）。終われば受け付ける。"""
    c = login()
    codex.hold()
    tid, cid = _start(c)
    codex.wait_reached()

    r = _post(c, message="続けて教えて", conversation_id=cid)
    assert (r.status_code, r.json()["detail"]) == (429, BUSY_CONVERSATION)
    codex.release()
    assert _events(c, tid)[-1]["type"] == "answer"

    tid2, cid2 = _start(c, message="続けて教えて", conversation_id=cid)
    assert cid2 == cid
    assert _events(c, tid2)[-1]["type"] == "answer"
    assert [m["role"] for m in _conversation(cid)["messages"]] == ["user", "assistant", "user", "assistant"]


# ===== 他人のターン =====

def test_other_user_cannot_read_or_stop_turn(codex, login):
    """持ち主でない利用者の stream は 404、stop は {"ok": false} で、ターンは止まらず最後まで進む。一覧にも出ない。"""
    owner, other = login(), login()
    codex.hold()
    tid, cid = _start(owner)
    codex.wait_reached()

    assert other.get(f"/chat/turns/{tid}/stream", params={"cursor": 0}).status_code == 404
    r = other.post(f"/chat/turns/{tid}/stop")
    assert (r.status_code, r.json()) == (200, {"ok": False})
    assert _running(other) == []

    codex.release()
    events = _events(owner, tid)
    assert _shape(events) == _COMPLETED_SEQUENCE
    assert _finished_run(tid)["status"] == "completed"
    assert other.get(f"/chat/turns/{tid}/stream", params={"cursor": 0}).status_code == 404


# ===== 確認カード =====

def test_clarify_card_ends_turn_and_reply_is_accepted_as_new_turn(codex, login):
    """確認カードが出たターンは question で終わり（実行中に残らない・記録は completed）、返事は同じ会話の新しいターンとして受け付けられる。"""
    c = login()
    tid, cid = _start(c, message=CLARIFY_MSG)
    events = _events(c, tid)
    assert events[-1]["type"] == "question" and not any(e["type"] == "answer" for e in events)
    q = events[-1]
    assert _finished_run(tid)["status"] == "completed"
    assert _running(c) == []

    reply = "\n".join([f"確認事項: {q['prompt']}", f"確認ID: {q['interaction_id']}",
                       f"選択: {q['options'][0]['label']}", f"元の依頼: {CLARIFY_MSG}"])
    tid2, cid2 = _start(c, message=reply, conversation_id=cid)
    assert tid2 != tid and cid2 == cid
    assert _events(c, tid2)[-1]["type"] == "answer"
    msgs = _conversation(cid)["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user", "assistant"]
    assert msgs[1]["answer"]["lens"] == "clarify" and msgs[3]["content"] == ANSWER


# ===== 起動のときの回収 =====

def test_startup_recovers_run_left_running_with_partial_record_and_note(codex, login):
    """実行中のまま残った実行の記録は、起動の処理で中断（process_exit）になり、会話に途中までの調査の記録・本文と中断の注記が残る。"""
    c = login()
    tid, cid = _start(c)
    assert _events(c, tid)[-1]["type"] == "answer"

    left_turn = uuid.uuid4().hex
    nodes = [{"type": "node", "id": "left-1", "kind": "tool", "label": "資料を検索", "detail": "途中", "status": "done"},
             {"type": "node", "id": "left-2", "kind": "think", "label": "まとめる", "detail": "途中", "status": "active"}]
    partial = "途中まで書いた回答の本文です。"
    with _connect() as db:
        db.execute("INSERT INTO messages (conversation_id, role, content, personal) VALUES (%s, 'user', %s, false)",
                   (cid, "続けて調べて"))
        db.execute("INSERT INTO chat_turn_runs (turn_id, conversation_id, user_id, status, started_at, progress, "
                   "events_dropped, save_failures) VALUES (%s, %s, %s, 'running', now(), %s, 0, 0)",
                   (left_turn, cid, c.uid,
                    Json({"nodes": nodes, "partial_text": partial})))

    with TestClient(app):
        pass

    run = _run_row(left_turn)
    assert (run["status"], run["end_reason"]) == ("interrupted", "process_exit")
    r = c.get(f"/conversations/{cid}")
    assert r.status_code == 200, r.text
    msgs = r.json()["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user", "assistant"]
    last = msgs[-1]
    assert partial in last["content"]
    assert last["answer"]["completion"] == "partial"
    assert "recovered_error" in [n["kind"] for n in last["answer"]["notices"]]
    assert "途中で止まった" in json.dumps(last["answer"]["notices"], ensure_ascii=False)
    assert {n["id"] for n in last["trace"]} == {"left-1", "left-2"}
