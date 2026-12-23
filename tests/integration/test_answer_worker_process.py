"""回答のワーカーを別のプロセス（`answer_worker.main`）で動かしたときの確かめ（実 Postgres。会話の削除の記録は Neo4j も使う）。

本物のワーカーを子プロセスで起こし、偽の codex（実行ファイル）で回答を途中で待たせて、落とす・止める・読み直す。
製品の関数は差し替えない。受付は試験のプロセスの API（TestClient）か、子プロセスの uvicorn。
"""
from __future__ import annotations

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import _answer_loop as AL

from _fake_bin import write_fake

pytestmark = [pytest.mark.integration, pytest.mark.slow]

ROOT = Path(__file__).resolve().parents[2]


class _Reached:
    """偽の codex が起動して依頼を受け取ったことを、目印のファイルで見る。"""

    def __init__(self, path: Path):
        self._path = path

    def wait(self, timeout: float) -> bool:
        return AL._until(self._path.exists, timeout)


_HOLDING_CODEX = r'''#!/usr/bin/env python3
import json, pathlib, sys, time
sig = pathlib.Path(r"__SIG__")
if sys.argv[1:] and sys.argv[-1] == "-":
    sys.stdin.read()
def emit(obj):
    print(json.dumps(obj, ensure_ascii=False))
    sys.stdout.flush()
emit({"type": "thread.started", "thread_id": "thread-hold-0001"})
(sig / "reached").write_text("1")
if (sig / "hold").exists():
    deadline = time.time() + 60
    while not (sig / "release").exists() and time.time() < deadline:
        time.sleep(0.02)
emit({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "偽の回答です。"}})
emit({"type": "turn.completed", "usage": {"input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 1,
      "reasoning_output_tokens": 0}})
'''


class FakeCodex:
    """偽の codex（実行ファイル）。`hold()` の間に起動された実行は `release()` まで回答を返さない。"""

    def __init__(self, tmp_path: Path):
        self.sig = tmp_path / "sig"
        self.sig.mkdir()
        self.mcp_keys = tmp_path / "mcp-keys"
        self.bindir = tmp_path / "bin"
        self.bindir.mkdir()
        exe = self.bindir / "codex"
        write_fake(exe, _HOLDING_CODEX.replace("__SIG__", str(self.sig)))
        self.received = _Reached(self.sig / "reached")

    def hold(self) -> None:
        (self.sig / "hold").write_text("1")

    def release(self) -> None:
        (self.sig / "release").write_text("1")

    def close(self) -> None:
        self.release()

    def spawn_worker(self, **kw):
        return AL.spawn_worker(fake_mcp_keys=self.mcp_keys, **kw)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """DB の初期化・偽の codex・管理者（互換モード）の頭脳を Codex にする。後で設定を戻す。"""
    from _world_setup import ensure_v1
    from sherpa import runtime_deps, store
    try:
        store.init_schema()
    except Exception as e:
        pytest.skip(f"DB down: {e}")
    ensure_v1()
    monkeypatch.setenv("SHERPA_AUTH_DISABLED", "1")
    users = tmp_path / "users"
    users.mkdir()
    monkeypatch.setenv("SHERPA_USERS_DIR", str(users))
    monkeypatch.setattr(runtime_deps, "_USERS_DIR", users)
    fake = FakeCodex(tmp_path)
    monkeypatch.setenv("PATH", f"{fake.bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("SHERPA_CODEX_OUTPUT_SCHEMA", "0")
    before_user = store.get_settings("admin")
    store.update_settings("admin", agent="codex", codex_model_provider="openai")
    yield fake
    fake.close()
    store.update_settings("admin", agent=before_user.get("agent") or "", codex_model_provider=before_user.get("codex_model_provider") or "")


def _client():
    from fastapi.testclient import TestClient
    from sherpa.api import app
    return TestClient(app)


def _post(c, **over):
    return c.post("/chat/turns", json={"message": "別のプロセスの確かめ", "world": "v1", "scope_all": True, **over})


def _run(turn_id: str) -> dict:
    from sherpa.store import chat_runs
    return chat_runs.get_run(turn_id)


def _messages(cid: int) -> list[dict]:
    from sherpa import store
    with store._connect() as c:
        return c.execute("SELECT role, content FROM messages WHERE conversation_id=%s ORDER BY id", (cid,)).fetchall()


def _wait_claimed(turn_id: str, timeout: float = 15.0) -> None:
    assert AL._until(lambda: (_run(turn_id) or {}).get("status") == "running", timeout), "ワーカーが取り出さなかった"


def test_killed_worker_leaves_interrupted_turn_with_note(env):
    """実行中にワーカーを SIGKILL すると、回収で行が中断（process_exit）になり、会話に中断の注記が残る。"""
    from sherpa import chat_run_journal as J
    env.hold()
    proc = env.spawn_worker()
    try:
        r = _post(_client())
        assert r.status_code == 200, r.text
        tid, cid = r.json()["turn_id"], r.json()["conversation_id"]
        assert env.received.wait(15), "偽の codex に依頼が届かなかった"
        _wait_claimed(tid)
        proc.kill()
        proc.wait(10)
        assert tid in J.recover_unfinished()
        run = _run(tid)
        assert (run["status"], run["end_reason"]) == ("interrupted", "process_exit")
        msgs = _messages(cid)
        assert msgs[0]["role"] == "user" and msgs[-1]["role"] == "assistant"
        assert J.INTERRUPTED_NOTICE in msgs[-1]["content"]
    finally:
        env.release()
        if proc.poll() is None:
            proc.kill()


def test_sigterm_stops_worker_within_its_wait_and_exits_zero(env):
    """実行中に SIGTERM を送ると、ワーカーは約 10 秒の待ちの中で終わり（終了コード 0）、ターンは停止か中断で終わる。"""
    env.hold()
    proc = env.spawn_worker()
    try:
        r = _post(_client())
        assert r.status_code == 200, r.text
        tid = r.json()["turn_id"]
        assert env.received.wait(15)
        _wait_claimed(tid)
        started = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(25) == 0
        assert time.monotonic() - started < 20
        assert _run(tid)["status"] in ("stopped", "interrupted")
    finally:
        env.release()
        if proc.poll() is None:
            proc.kill()


def test_worker_that_loses_its_liveness_connection_stops_its_turn_and_exits_nonzero(env):
    """生死の lock の接続を DB の側から切ると、ワーカーは心拍の間隔のうちに気づき、実行中のターンを止めて、0 でない終了コードで終わる。"""
    from sherpa.store import workers as store_workers
    env.hold()
    proc = env.spawn_worker(beat_seconds=0.3)
    try:
        (worker_id,) = [w["worker_id"] for w in store_workers.list_live("answer") if w["pid"] == proc.pid]
        r = _post(_client())
        assert r.status_code == 200, r.text
        tid = r.json()["turn_id"]
        assert env.received.wait(15)
        _wait_claimed(tid)
        assert AL.drop_liveness_connection(worker_id) == 1
        code = proc.wait(25)
        assert code not in (0, 78)
        assert _run(tid)["status"] in ("stopped", "interrupted")
        assert _post(_client()).status_code == 503
    finally:
        env.release()
        if proc.poll() is None:
            proc.kill()


def test_reception_without_live_worker_is_503_and_creates_nothing(env):
    """同じ版の生きている回答のワーカーが居なければ、受付は 503。会話も実行の記録も増えない。"""
    from sherpa import store
    with store._connect() as c:
        before = c.execute("SELECT (SELECT count(*) FROM conversations WHERE user_id='admin') AS conv, "
                           "(SELECT count(*) FROM chat_turn_runs WHERE user_id='admin') AS runs").fetchone()
    r = _post(_client())
    assert r.status_code == 503, r.text
    assert "回答を作る処理が動いていない" in r.json()["detail"]
    with store._connect() as c:
        after = c.execute("SELECT (SELECT count(*) FROM conversations WHERE user_id='admin') AS conv, "
                          "(SELECT count(*) FROM chat_turn_runs WHERE user_id='admin') AS runs").fetchone()
    assert after == before


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _sse(port: int, turn_id: str, cursor: int, limit: int | None = None) -> list[dict]:
    """本物の HTTP で購読し、`limit` 件読んだら切る（None なら終わりまで）。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    conn.request("GET", f"/chat/turns/{turn_id}/stream?cursor={cursor}")
    resp = conn.getresponse()
    assert resp.status == 200
    out: list[dict] = []
    try:
        while limit is None or len(out) < limit:
            line = resp.fp.readline()
            if not line:
                break
            if line.startswith(b"data: "):
                out.append(json.loads(line[6:]))
    finally:
        conn.close()
    return out


def test_real_http_reader_disconnects_midway_and_resumes_from_cursor(env):
    """API（uvicorn）とワーカーを別のプロセスにして、実行中に途中まで読んで切り、cursor から読み直すと、続きだけが届き、合わせると全部になる。"""
    env.hold()
    port = _free_port()
    api_env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")])}
    api = subprocess.Popen([sys.executable, "-m", "uvicorn", "sherpa.api:app", "--host", "127.0.0.1", "--port", str(port),
                            "--log-level", "warning"], cwd=ROOT, env=api_env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    proc = env.spawn_worker()
    try:
        def _up():
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                c.request("GET", "/healthz")
                return c.getresponse().status == 200
            except OSError:
                return False
        assert AL._until(_up, 60), "API が起動しなかった"
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        c.request("POST", "/chat/turns", body=json.dumps({"message": "読み直しの確かめ", "world": "v1", "scope_all": True}),
                  headers={"Content-Type": "application/json"})
        resp = c.getresponse()
        body = json.loads(resp.read())
        c.close()
        assert resp.status == 200, body
        tid = body["turn_id"]
        assert env.received.wait(15)
        first = _sse(port, tid, 0, limit=1)
        assert len(first) == 1
        env.release()
        rest = _sse(port, tid, len(first))
        full = _sse(port, tid, 0)
        assert rest and rest[-1]["type"] == "answer"
        assert first + rest == full
    finally:
        env.release()
        AL.stop_worker(proc)
        api.send_signal(signal.SIGTERM)
        try:
            api.wait(30)
        except subprocess.TimeoutExpired:
            api.kill()


def test_deleting_conversation_while_codex_runs_in_worker_process_is_refused(env):
    """回答のワーカーが別のプロセスで Codex を実行している会話の削除は 409 で、会話も Codex の作業フォルダ（`.codex-sessions/{会話}`）も残る。
    実行が終わった後の削除は 200 で、作業フォルダも消える。"""
    from _world_setup import TEST_WORLD_ID
    from sherpa import runtime_deps, store
    env.hold()
    proc = env.spawn_worker()
    try:
        c = _client()
        r = _post(c, world=TEST_WORLD_ID)
        assert r.status_code == 200, r.text
        tid, cid = r.json()["turn_id"], r.json()["conversation_id"]
        assert env.received.wait(30), "偽の codex まで来なかった"
        sessions = runtime_deps._USERS_DIR / "admin" / "workspace" / ".codex-sessions" / str(cid)
        assert sessions.is_dir()
        d = c.delete(f"/conversations/{cid}")
        assert d.status_code == 409, d.text
        assert sessions.is_dir()
        assert store.owns_conversation("admin", cid)
        env.release()
        assert AL.wait_done(tid, 30)
        assert _run(tid)["conversation_id"] == cid
        d = c.delete(f"/conversations/{cid}")
        assert d.status_code == 200, d.text
        assert not sessions.exists()
    finally:
        env.release()
        AL.stop_worker(proc)


def test_killed_worker_leaves_its_codex_job_failed_interrupted_and_returns_the_slot(env):
    """外部ジョブを実行中のワーカーを SIGKILL すると、回収でジョブが `failed(interrupted)` になり、枠が返る。"""
    import uuid
    from sherpa import chat_run_journal as J
    from sherpa import store
    from sherpa.store import api_keys
    from sherpa.store import codex_jobs as store_jobs
    from sherpa.store import workers as store_workers
    proc = env.spawn_worker()
    try:
        (worker_id,) = [w["worker_id"] for w in store_workers.list_live("answer") if w["pid"] == proc.pid]
        key = api_keys.insert_api_key(f"h-{uuid.uuid4().hex}", "sk_test", "job-kill", "test")
        job_id = store_jobs.new_job_id()
        store_jobs.insert_job(job_id=job_id, key_id=key["id"], world="v1", query="実行中に落ちる", scope_paths=[],
                              depth="standard")
        with store._connect() as c:
            c.execute("UPDATE codex_jobs SET status='running', started_at=now(), claimed_by=%s WHERE id=%s",
                      (worker_id, job_id))
            c.execute("INSERT INTO codex_job_slots (job_id) VALUES (%s)", (job_id,))
        J.recover_unfinished()
        assert store_jobs.get_job(job_id)["status"] == "running", "生きているワーカーのジョブを回収した"
        proc.kill()
        proc.wait(10)
        J.recover_unfinished()
        row = store_jobs.get_job(job_id)
        assert (row["status"], row["error_code"]) == ("failed", "interrupted")
        with store._connect() as c:
            assert c.execute("SELECT 1 FROM codex_job_slots WHERE job_id=%s", (job_id,)).fetchone() is None
    finally:
        if proc.poll() is None:
            proc.kill()


def test_plugin_reload_reads_each_process_and_recovers_without_restart(env, tmp_path, monkeypatch):
    import shutil

    from sherpa import answer_diagnostic, plugin_directory, store

    # 別プロセスの確認に、API試験の常駐スレッドが代理で返信しないようにする。
    monkeypatch.setattr(answer_diagnostic.relay, "reply_to_answer_probe", lambda version: None)
    web, worker = tmp_path / "web", tmp_path / "worker"
    for root in (web, worker):
        shutil.copytree(ROOT / "examples/chat-extensions/brief", root / "brief")
    extra = worker / "export-notes"
    extra.mkdir()
    shutil.copyfile(ROOT / "examples/chat-extensions/export-notes/manifest.json", extra / "manifest.json")
    monkeypatch.setenv("SHERPA_CHAT_EXTENSIONS_DIR", str(web))
    monkeypatch.delenv("SHERPA_CHAT_EXTENSIONS", raising=False)
    original = plugin_directory.switches()
    recorded = plugin_directory.revisions()
    client = _client()
    proc = env.spawn_worker(env={"SHERPA_CHAT_EXTENSIONS_DIR": str(worker),
                                 "SHERPA_CHAT_EXTENSIONS": ""})

    def reload_items():
        data = client.post("/admin/chat-plugins/reload").json()
        assert data["worker_status"] == "ok"
        brief, failed = data["items"]
        assert failed["id"] == "export-notes" and "prompt.md" in failed["worker_error"]
        return brief

    try:
        item = reload_items()
        assert not item["enabled"] and not client.get("/chat/extensions").json()
        initial = item["revision"]
        toggle = "/admin/chat-plugins/toggle"
        change = {"id": "brief", "enabled": True, "revision": initial}
        assert item["worker_revision"] == initial
        (web / "brief/prompt.md").write_text("新しい指示", encoding="utf-8")
        changed = reload_items()
        assert changed["revision"] != initial == changed["worker_revision"]
        assert client.post(toggle, json=change).status_code == 409
        shutil.copyfile(web / "brief/prompt.md", worker / "brief/prompt.md")
        change["revision"] = changed["revision"]
        assert client.post(toggle, json=change).json() == {"enabled": True}
        assert reload_items()["enabled"]
        assert reload_items()["enabled_revision"] == changed["revision"]
        panel, = client.get("/chat/extensions").json()
        assert panel["revision"] == changed["revision"]
        for root in (web, worker):
            (root / "brief/prompt.md").write_text("両方が変更された指示", encoding="utf-8")
        after = reload_items()
        assert after["revision"] == after["worker_revision"] != after["enabled_revision"]
        assert after["enabled_revision"] == changed["revision"]
        assert client.post(toggle, json=dict(change, revision=after["revision"])).status_code == 409
        assert plugin_directory.revisions()["brief"] == changed["revision"]
        store.set_system_settings("admin", {plugin_directory.REVISIONS: {"brief": "broken"}})
        assert reload_items()["revision_error"]
        (web / "brief/prompt.md").unlink()
        assert client.post(toggle, json=dict(change, enabled=False, revision=None)).json() == {"enabled": False}
        shutil.copyfile(worker / "brief/prompt.md", web / "brief/prompt.md")
        monkeypatch.setenv("SHERPA_CHAT_EXTENSIONS", "brief")
        assert client.get("/chat/extensions").json() == []
        assert not reload_items()["enabled"]
        assert proc.poll() is None
    finally:
        store.set_system_settings("admin", {plugin_directory.SETTING: original, plugin_directory.REVISIONS: recorded})
        AL.stop_worker(proc)
