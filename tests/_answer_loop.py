"""試験で回答のワーカー（取り出しのループ）を同じプロセスのスレッドで動かす道具と、表を通して試験の実行の本体を流す道具。

- `AnswerLoop`: `answer_worker.run(stop)` をスレッドで起こし、`close()` で止める。
- `start_turn(...)`: 受付（`chat_turns.start_turn`）に、試験の実行の本体（`run_fn_factory(conversation_id) -> run_fn`）の目印だけを
  依頼の中身として渡す。取り出したワーカーが `chat_run.run_fn_factory_from_request` を呼んだとき、目印のある依頼だけ試験の本体を返す
  （目印の無い依頼は本物の組み立てへ回す）。
- `wait_done(turn_id)`: 行が終わりの状態になるまで待つ（スレッドの取っ手は受付の側に無い）。
- `spawn_worker()`: 回答のワーカーを子プロセス（`answer_worker.main`・今の環境変数を継ぐ）で起こし、心拍が見えるまで待つ。
  思考の段の間隔は子の中で 0 にする（試験の側だけの起こし方）。
- どちらの形も、外部ジョブの取り出しのループ（`codex_jobs_worker._run_loop`）は回さない（共有の DB に残るほかの試験の待ちジョブを拾って
  Codex を起こさない）。外部ジョブの試験は `codex_jobs_worker.dispatch_cycle()` を呼んで進める。持ち主の名前・取消の見張り・停止は製品のまま。
"""
from __future__ import annotations

import os
import pathlib
import signal
import subprocess
import sys
import threading
import time
import uuid

from sherpa import answer_worker, chat_run, chat_turns, codex_jobs_worker
from sherpa.store import chat_runs
from sherpa.store import workers as store_workers

ROOT = pathlib.Path(__file__).resolve().parents[1]

_MARK = "test_run"
_FACTORIES: dict = {}
_LOCK = threading.Lock()


def _install() -> None:
    real = getattr(chat_run.run_fn_factory_from_request, "_test_real", None)
    if real is not None:
        return
    real = chat_run.run_fn_factory_from_request

    def _dispatch(request):
        with _LOCK:
            factory = _FACTORIES.pop(request.get(_MARK), None) if isinstance(request, dict) else None
        return factory if factory is not None else real(request)

    _dispatch._test_real = real
    chat_run.run_fn_factory_from_request = _dispatch


REAL_JOB_LOOP = codex_jobs_worker._run_loop  # 製品の取り出しのループ（製品のループそのものを確かめる試験が戻して使う）


def _no_job_loop() -> None:
    codex_jobs_worker._run_loop = lambda: None


def start_turn(*, uid: str, conversation_factory, run_fn_factory, known_conversation_id=None,
               scope_paths=None) -> chat_turns.StartedTurn:
    """受付を通して、試験の実行の本体でターンを流す（受付の引数の形は `chat_turns.start_turn` と同じ）。"""
    _install()
    token = uuid.uuid4().hex
    with _LOCK:
        _FACTORIES[token] = run_fn_factory
    try:
        return chat_turns.start_turn(uid=uid, conversation_factory=conversation_factory,
                                     request={_MARK: token, "uid": uid, "world": "v1"},
                                     known_conversation_id=known_conversation_id, scope_paths=scope_paths)
    except BaseException:
        with _LOCK:
            _FACTORIES.pop(token, None)
        raise


def _until(cond, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return False


def status(turn_id: str):
    run = chat_runs.get_run(turn_id)
    return run["status"] if run else None


def wait_done(turn_id: str, timeout: float = 10.0) -> bool:
    """行が終わりの状態になる（または消える）まで待つ。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if status(turn_id) not in chat_runs.UNFINISHED:
            return True
        time.sleep(0.02)
    return False


def wait_live(*, worker_id: str | None = None, pid: int | None = None, timeout: float = 30.0) -> bool:
    """回答のワーカーの心拍（`worker_id` か `pid` が一致する・止まる途中でない）が見えるまで待つ。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            for w in store_workers.list_live("answer"):
                if w["state"] != "stopping" and (w["worker_id"] == worker_id or (pid is not None and w["pid"] == pid)):
                    return True
        except Exception:
            pass
        time.sleep(0.05)
    return False


_CHILD = """
import os, sys
from sherpa import chat_service, chat_run_journal, codex_jobs_worker
chat_service._STREAM_PACE = 0.0
codex_jobs_worker._run_loop = lambda: None
if os.environ.get("ANSWER_LOOP_FAKE_MCP_KEYS"):
    import _mcp_window_fake
    _mcp_window_fake.install(setattr, os.environ["ANSWER_LOOP_FAKE_MCP_KEYS"])
if len(sys.argv) > 1 and sys.argv[1]:
    chat_run_journal.RECOVER_INTERVAL_SECONDS = float(sys.argv[1])
from sherpa import answer_worker
if len(sys.argv) > 2:
    answer_worker.BEAT_SECONDS = float(sys.argv[2])
sys.exit(answer_worker.main([]))
"""


def spawn_worker(*, env: dict | None = None, recover_interval: float | None = None,
                 beat_seconds: float | None = None, timeout: float = 30.0,
                 fake_mcp_keys=None) -> subprocess.Popen:
    """回答のワーカーを子プロセスで起こし、心拍が見えるまで待って返す（見えなければ止めて例外）。
    `fake_mcp_keys`（控えの置き場）を渡すと、子の中で道具のサーバーの窓口の境界を偽物にする（`tests/_mcp_window_fake.py`）。"""
    args = [sys.executable, "-c", _CHILD, "" if recover_interval is None else str(recover_interval)] \
        + ([str(beat_seconds)] if beat_seconds is not None else [])
    child_env = {**os.environ, **(env or {}),
                 "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "tests"), os.environ.get("PYTHONPATH", "")])}
    if fake_mcp_keys is not None:
        child_env["ANSWER_LOOP_FAKE_MCP_KEYS"] = str(fake_mcp_keys)
    proc = subprocess.Popen(args, cwd=ROOT, env=child_env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if not wait_live(pid=proc.pid, timeout=timeout):
        stop_worker(proc)
        raise AssertionError(f"回答のワーカーの子プロセスが動き出さなかった: {proc.stderr.read() if proc.stderr else ''}")
    return proc


def drop_liveness_connection(worker_id: str) -> int:
    """回答のワーカーの生死の lock を持つ接続を、DB の側から切る（`pg_terminate_backend`）。切った数を返す。"""
    key = store_workers._lock_key(worker_id)
    with store_workers._connect() as c:
        return len(c.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype='advisory' AND granted "
            "AND classid::bigint = %s AND objid::bigint = %s AND objsubid = 1",
            ((key >> 32) & 0xFFFFFFFF, key & 0xFFFFFFFF)).fetchall())


def stop_worker(proc: subprocess.Popen, timeout: float = 30.0) -> int | None:
    """SIGTERM で止めて終わるのを待つ（終わらなければ SIGKILL）。終了コードを返す。"""
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(10)
    return proc.returncode


class AnswerLoop:
    """同じプロセスのスレッドで動く回答のワーカー。"""

    def __init__(self):
        self.stop = threading.Event()
        self.worker_id = answer_worker.new_worker_id()
        self.thread = threading.Thread(target=answer_worker.run, args=(self.stop,),
                                       kwargs={"worker_id": self.worker_id}, daemon=True, name="test-answer-worker")

    def start(self) -> "AnswerLoop":
        _install()
        _no_job_loop()
        self.thread.start()
        wait_live(worker_id=self.worker_id)
        return self

    def close(self, timeout: float = 20.0) -> None:
        self.stop.set()
        self.thread.join(timeout)
