"""Codex ジョブ（外部 API の非同期 Codex 実行・`C-EXT-CODEXJOB-*`）の契約テスト。

要 Postgres。DB 不可は SKIP。Codex CLI は外部境界のため偽の実行ファイルを PATH に差し込む
（内部関数の monkeypatch では成立させない）。取り出しのループは試験の回答のワーカーでは回さないため（`_answer_loop`）、
各テストは `codex_jobs_worker.dispatch_cycle()` を直接呼んでジョブを進め（持ち主は試験の回答のワーカー）、完了まで短い間隔で
ポーリングする。`codex_mode=plain` に固定し、最小の偽 codex（`agent_message` 1件＋`turn.completed`）で
決定的に完走させる。

同時実行の合算枠・取消と完了の競合（`mark_cancelled`/`mark_completed` の `WHERE status='running'`
原子的 UPDATE）・保存期間の失効は DB/チャット側の不変条件のため、本物の API を軽い入力で呼んで確かめる。
"""
from __future__ import annotations

import os
import stat
import threading
import time

import pytest
from fastapi.testclient import TestClient

from _test_users import register_test_uid
from sherpa import auth, codex_jobs_worker, store
from sherpa.api import app
from sherpa.store import codex_jobs as store_jobs

client = TestClient(app, raise_server_exceptions=True)


def _sfx() -> str:
    return str(int(time.time() * 1000))[-8:]


@pytest.fixture(autouse=True)
def _db():
    try:
        store.init_schema()
    except Exception as e:
        pytest.skip(f"DB down: {e}")


def _mk_admin(sfx: str) -> tuple[str, str]:
    uid = f"cjadm{sfx}"
    pw = f"pw-{uid}"
    store.upsert_user(uid, email=f"{uid}@ex.local", display_name=uid.upper(),
                      password_hash=auth.hash_password(pw), role="admin", status="active")
    register_test_uid(uid)
    return uid, pw


def _login(uid: str, pw: str) -> None:
    r = client.post("/auth/login", json={"username": uid, "password": pw})
    assert r.status_code == 200, f"login failed: {r.text}"


def _logout() -> None:
    client.post("/auth/logout")


def _issue_key(label: str, allowed_worlds=None) -> dict:
    payload = {"label": label}
    if allowed_worlds is not None:
        payload["allowed_worlds"] = allowed_worlds
    r = client.post("/ext/v1/admin/keys", json=payload)
    assert r.status_code == 200, r.text
    return r.json()


def _submit(payload: dict, api_key: str | None = None):
    headers = {"X-API-Key": api_key} if api_key else {}
    return client.post("/ext/v1/codex/jobs", json=payload, headers=headers)


def _status(job_id: str, api_key: str):
    return client.get(f"/ext/v1/codex/jobs/{job_id}", headers={"X-API-Key": api_key})


def _result(job_id: str, api_key: str):
    return client.get(f"/ext/v1/codex/jobs/{job_id}/result", headers={"X-API-Key": api_key})


def _cancel(job_id: str, api_key: str):
    return client.post(f"/ext/v1/codex/jobs/{job_id}/cancel", headers={"X-API-Key": api_key})


# ---- 偽 codex（外部境界のみを偽装・内部関数は monkeypatch しない）----

_FAKE_CODEX_PY = r'''#!/usr/bin/env python3
import json
import sys

args = sys.argv[1:]
if args[:2] == ["login", "status"]:
    print("Logged in")
    sys.exit(0)
if args and args[-1] == "-":   # プロンプトは argv でなく標準入力から渡される
    args = args[:-1] + [sys.stdin.read()]
print(json.dumps({"type": "thread.started", "thread_id": "SID-CODEXJOB"}))
print(json.dumps({"type": "item.completed",
                  "item": {"id": "m0", "type": "agent_message",
                           "text": "障害の記録を確認しました。\n\n参照した資料:\n- 4期/04_運用/障害記録.md"}}))
print(json.dumps({"type": "turn.completed", "usage": {
    "input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5, "reasoning_output_tokens": 0}}))
'''


def _write_fake_codex(bin_dir) -> None:
    script = bin_dir / "codex"
    script.write_text(_FAKE_CODEX_PY)
    mode = script.stat().st_mode
    script.chmod(mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    """偽 codex を PATH に差し込み、Codex の既定の接続先を `openai`・`codex_mode=plain` に固定する。共有 dev DB の
    全体設定（`check_available()`/`_execute_job` が読む Codex の接続設定）は他の検証で変わっていることがあるため、
    テストの間だけ固定し終了時に元へ戻す。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_fake_codex(bin_dir)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    prev_default = store.get_system_settings().get("codex_default_model_provider")
    store.set_system_settings("admin-uid", {"codex_mode": "plain", "codex_default_model_provider": "openai"})
    try:
        yield
    finally:
        store.set_system_settings("admin-uid", {"codex_mode": None, "codex_default_model_provider": prev_default})


def _dispatch_and_wait(job_id: str, timeout: float = 20.0) -> dict:
    from sherpa import codex_jobs_worker
    codex_jobs_worker.dispatch_cycle()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = store_jobs.get_job(job_id)
        if job is not None and job["status"] not in ("queued", "running"):
            return job
        time.sleep(0.05)
    pytest.fail(f"job {job_id} did not reach a terminal state in time")




def _new_keys(*labels: str, allowed_worlds=None) -> list[dict]:
    """管理者でログインして鍵を発行し、ログアウトする。"""
    sfx = _sfx()
    adm_uid, adm_pw = _mk_admin(sfx)
    _login(adm_uid, adm_pw)
    try:
        return [_issue_key(f"{label}-{sfx}", allowed_worlds=allowed_worlds) for label in labels]
    finally:
        _logout()


def _register_destination(key_id: int, secret: str = "whsec-test") -> None:
    """鍵に通知先を直接登録する（登録 API の検証は別契約・ここでは受付と送信だけを見る）。"""
    with store._connect() as c:
        c.execute("UPDATE api_keys SET webhook_url=%s, webhook_secret=%s WHERE id=%s",
                  ("http://hooks.example.test/codex", secret, key_id))


def _keyed(label: str, with_destination: bool) -> dict:
    issued = _new_keys(label)[0]
    if with_destination:
        _register_destination(issued["id"])
    return issued


def _submit_job(key: str, query: str, **extra) -> str:
    if "scope_paths" not in extra and "scope_all" not in extra:
        extra = {**extra, "scope_all": True}   # 範囲の指定は必須（省略は 422）。指定の無い呼び出しは全体を明示して流す
    r = _submit({"world": "v1", "query": query, **extra}, api_key=key)
    assert r.status_code == 202, r.text
    return r.json()["job_id"]


def _expire(job_id: str) -> None:
    from datetime import datetime, timedelta, timezone
    from sherpa.store.db import _connect
    with _connect() as c:
        c.execute("UPDATE codex_jobs SET expires_at=%s WHERE id=%s",
                  (datetime.now(timezone.utc) - timedelta(days=1), job_id))


def _complete_directly(key_id: int, query: str, **mark_completed_kw) -> str:
    """ワーカーが呼ぶのと同じ `insert_job`/`claim_queued_jobs`/`mark_completed` を直接呼んでジョブを完了させる
    （Codex 実行そのものは関与しない DB 層の契約用）。"""
    job_id = store_jobs.new_job_id()
    store_jobs.insert_job(job_id=job_id, key_id=key_id, world="v1", query=query, scope_paths=[],
                          depth="standard")
    claimed = store_jobs.claim_queued_jobs(1, owner=codex_jobs_worker._owner)
    assert [j["id"] for j in claimed] == [job_id]   # 共有 DB に他の queued ジョブが無いことの保険
    store_jobs.mark_completed(job_id, answer=f"{query}の回答", sources=[], unconfirmed_items=[],
                              elapsed_ms=5, **mark_completed_kw)
    return job_id


@pytest.fixture
def sent_notices(monkeypatch):
    """HTTP 送信（外部境界）だけを差し替える。配送待ちへの保存は本物で、`deliver()` で送り手を1周させて送る。"""
    from sherpa import outbox_sender, webhooks

    class _Sent(list):
        def deliver(self) -> "_Sent":
            """配送待ちに保存済みの通知を送り手に1周させて送る。"""
            outbox_sender.run_due({"webhook": webhooks.KIND})
            return self

        def of(self, *job_ids) -> list:
            """この試験のジョブの通知だけ（共有の DB に残るほかの試験の通知は数えない）。"""
            import json
            return [n for n in self if json.loads(n["body"]).get("job_id") in job_ids]

    sent = _Sent()
    monkeypatch.setattr(webhooks, "assert_webhook_url_allowed", lambda url, **kw: None)
    monkeypatch.setattr(webhooks, "_send_once",
                        lambda url, secret, body, rid, event: sent.append(
                            {"url": url, "secret": secret, "body": body, "rid": rid, "event": event}))
    return sent


# ===== 受付 =====

@pytest.mark.parametrize("case,payload,status", [
    ("webhook_without_destination", {"world": "v1", "query": "x", "webhook": True, "scope_all": True}, 422),
    ("world_out_of_key_scope", {"world": "other-world-xyz", "query": "x", "scope_all": True}, 403),
    # 範囲（scope_all か scope_paths）の指定が無いのは 422（全体にしない）
    ("scope_missing", {"world": "v1", "query": "x"}, 422),
    ("scope_both", {"world": "v1", "query": "x", "scope_all": True, "scope_paths": ["4期"]}, 422),
    # Codex が今実行できないなら受付時点で 503（ほかの回答の道へ黙って切り替えない）
    ("codex_unavailable", {"world": "v1", "query": "x", "scope_all": True}, 503),
])
def test_codex_job_submission_rejections(monkeypatch, case, payload, status):
    if case == "codex_unavailable":
        def _boom():
            raise codex_jobs_worker.CodexUnavailable("codex CLI が見つかりません")
        monkeypatch.setattr(codex_jobs_worker, "check_available", _boom)
    issued = _new_keys(f"cj-{case}", allowed_worlds=["v1"] if case == "world_out_of_key_scope" else None)[0]
    r = _submit(payload, api_key=issued["key"])
    assert r.status_code == status, r.text


def test_codex_job_webhook_true_accepted_with_destination_and_notified_on_completion(
        fake_codex, sent_notices):
    import hashlib
    import hmac
    import json
    from sherpa import webhooks
    issued = _keyed("cj-wh-ok", with_destination=True)
    job_id = _submit_job(issued["key"], "通知テスト", webhook=True)
    assert store_jobs.get_job(job_id)["status"] == "queued"
    assert sent_notices.of(job_id) == []           # 終了前には送らない

    job = _dispatch_and_wait(job_id)
    assert job["status"] == "completed"
    deadline = time.monotonic() + 5                # 通知は状態の確定（commit）の後に送る＝少し遅れて届く
    while not sent_notices.deliver().of(job_id) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert len(sent_notices.of(job_id)) == 1       # 遷移1回につき通知1回
    n = sent_notices.of(job_id)[0]
    body = json.loads(n["body"])
    assert set(body) == {"event", "job_id", "status", "finished_at"}   # 回答本文は載せない
    assert body["event"] == "codex_job.completed" and body["status"] == "completed"
    assert body["job_id"] == job_id and body["finished_at"]
    assert n["event"] == "codex_job.completed"
    expected = "sha256=" + hmac.new(b"whsec-test", n["body"], hashlib.sha256).hexdigest()
    assert webhooks._sign("whsec-test", n["body"]) == expected


def test_codex_job_webhook_cancel_queued_and_failed_notify_once_each(fake_codex, sent_notices):
    import json
    issued = _keyed("cj-wh-term", with_destination=True)
    j1 = _submit_job(issued["key"], "取消", webhook=True)
    assert _cancel(j1, issued["key"]).json()["status"] == "cancelled"
    _cancel(j1, issued["key"])                     # 冪等な再取消では再送しない
    j2 = _submit_job(issued["key"], "失敗", webhook=True)
    store_jobs.mark_failed(j2, error_code="codex_failed", from_status="queued")
    events = [(json.loads(n["body"])["event"], json.loads(n["body"])["job_id"]) for n in sent_notices.deliver().of(j1, j2)]
    assert sorted(events) == sorted([("codex_job.cancelled", j1), ("codex_job.failed", j2)])


def test_codex_job_webhook_not_sent_when_not_requested_or_destination_removed(fake_codex, sent_notices):
    issued = _keyed("cj-wh-none", with_destination=True)
    j1 = _submit_job(issued["key"], "希望なし")
    _cancel(j1, issued["key"])
    j2 = _submit_job(issued["key"], "宛先消去", webhook=True)
    with store._connect() as c:
        c.execute("UPDATE api_keys SET webhook_url=NULL, webhook_secret=NULL WHERE id=%s", (issued["id"],))
    _cancel(j2, issued["key"])
    assert sent_notices.deliver().of(j1, j2) == []


# ===== 受付→状態→結果の一巡 =====

def test_codex_job_round_trip_completed(fake_codex):
    issued = _new_keys("cj-ok")[0]
    r = _submit({"world": "v1", "query": "税率改定の障害は？", "scope_all": True}, api_key=issued["key"])
    assert r.status_code == 202, r.text
    assert r.json()["status"] == "queued"
    job_id = r.json()["job_id"]

    sr = _status(job_id, issued["key"])
    assert sr.status_code == 200, sr.text
    assert sr.json()["status"] == "queued"
    assert sr.headers.get("Retry-After") == "30"
    assert "started_at" not in sr.json()   # まだ起きていない時刻は項目ごと省く

    job = _dispatch_and_wait(job_id)
    assert job["status"] == "completed", job

    sr2 = _status(job_id, issued["key"])
    assert sr2.status_code == 200, sr2.text
    assert sr2.json()["status"] == "completed"
    assert sr2.json()["started_at"] is not None and sr2.json()["finished_at"] is not None
    assert "Retry-After" not in sr2.headers   # 終了状態には付けない

    rr = _result(job_id, issued["key"])
    assert rr.status_code == 200, rr.text
    rbody = rr.json()
    assert rbody["answer"].startswith("障害の記録を確認しました。")
    assert [s["doc_id"] for s in rbody["sources"]] == ["4期/04_運用/障害記録.md"]
    assert isinstance(rbody["unconfirmed_items"], list)
    assert isinstance(rbody["elapsed_ms"], int) and rbody["elapsed_ms"] >= 0


def test_codex_job_keeps_outside_scope_note_and_drops_excluded_sources(fake_codex, monkeypatch):
    """ジョブの保存・結果に、範囲の外の注記を保ち、除外の資料は出さない。"""
    import json
    from sherpa import path_rules
    doc = "4期/04_運用/障害記録.md"
    issued = _new_keys("cj-note")[0]
    monkeypatch.setenv(path_rules.ENV_KEY, json.dumps(
        {"v1": [{"path": "4期/04_運用", "kind": "priority", "outside_scope": True}]}))
    job_id = _submit_job(issued["key"], "注記", scope_paths=["4期/01_標準"])
    assert _dispatch_and_wait(job_id)["status"] == "completed"
    assert _result(job_id, issued["key"]).json()["sources"] == [{"doc_id": doc, "note": path_rules.NOTE_OUTSIDE_SCOPE}]
    monkeypatch.setenv(path_rules.ENV_KEY, json.dumps({"v1": [{"path": "4期/04_運用", "kind": "exclude", "outside_scope": False}]}))
    job2 = _submit_job(issued["key"], "除外")
    assert _dispatch_and_wait(job2)["status"] == "completed"
    assert _result(job2, issued["key"]).json()["sources"] == []


def test_codex_job_result_investigation_field_present_absent_and_cleared_on_expiry():
    """`investigation` は記録がある完了ジョブにだけ付き（`response_model_exclude_none`）、保存期間（7日）
    経過で他の結果列と一緒に消える。"""
    issued, issued_no_ledger = _new_keys("cj-inv", "cj-inv-none")
    investigation = {"complete": True, "truncated": False,
                     "manifest": {"question_kind": "qa", "created_at": "2026-10-01T00:00:00Z",
                                  "items": ["i1"]},
                     "items": {"i1": {"id": "i1", "kind": "qa", "subject": "対象A",
                                      "required_checks": ["source"],
                                      "evidence": [{"kind": "source", "path": "a/b.md", "line": 1}],
                                      "status": "source_confirmed", "reason": "", "owner": "main"}},
                     "coverage": {"i1": ["hit"]}}
    job_id = _complete_directly(issued["id"], "記録あり", investigation=investigation)
    job_id_none = _complete_directly(issued_no_ledger["id"], "記録なし")   # investigation 省略＝None

    rr = _result(job_id, issued["key"])
    assert rr.status_code == 200, rr.text
    inv = rr.json()["investigation"]
    assert inv["complete"] is True and inv["truncated"] is False
    assert inv["items"]["i1"]["status"] == "source_confirmed"
    assert inv["manifest"]["question_kind"] == "qa"

    rr_none = _result(job_id_none, issued_no_ledger["key"])
    assert rr_none.status_code == 200, rr_none.text
    assert "investigation" not in rr_none.json()   # 記録が無ければ項目ごと省く

    _expire(job_id)
    rr_expired = _result(job_id, issued["key"])
    assert rr_expired.status_code == 410, rr_expired.text
    assert store_jobs.get_job(job_id)["investigation"] is None   # 他の結果列と一緒に消える


def test_codex_job_result_before_completion_409_and_other_key_404(fake_codex):
    issued, other = _new_keys("cj-409", "cj-409-other")
    job_id = _submit_job(issued["key"], "まだ終わっていない質問")

    rr = _result(job_id, issued["key"])
    assert rr.status_code == 409, rr.text
    assert rr.json()["status"] == "queued"
    assert "error_code" not in rr.json()

    # 別の鍵のジョブは状態照会・結果取得・取消のいずれも 404（存在を漏らさない）。
    assert _status(job_id, other["key"]).status_code == 404
    assert _result(job_id, other["key"]).status_code == 404
    assert _cancel(job_id, other["key"]).status_code == 404

    _dispatch_and_wait(job_id)   # 後片付け（実行させて終わらせる）


def test_codex_job_cancel_queued_is_idempotent(fake_codex):
    issued = _new_keys("cj-cancel")[0]
    job_id = _submit_job(issued["key"], "取消テスト")

    for _ in range(2):   # 冪等: 既に終端状態でも 200・同じ結果
        c = _cancel(job_id, issued["key"])
        assert c.status_code == 200, c.text
        assert c.json()["status"] == "cancelled"

    rr = _result(job_id, issued["key"])
    assert rr.status_code == 409, rr.text
    assert rr.json()["status"] == "cancelled"
    assert "error_code" not in rr.json()   # error_code は failed のときだけ


def test_codex_job_expired_after_retention_returns_410(fake_codex):
    issued = _new_keys("cj-exp")[0]
    job_id = _submit_job(issued["key"], "保存期間テスト")
    _dispatch_and_wait(job_id)
    _expire(job_id)

    rr = _result(job_id, issued["key"])
    assert rr.status_code == 410, rr.text
    assert rr.json() == {"status": "expired"}

    sr = _status(job_id, issued["key"])
    assert sr.status_code == 200, sr.text
    assert sr.json()["status"] == "expired"

    row = store_jobs.get_job(job_id)
    assert row["answer"] is None and row["query"] is None and row["sources"] is None


def test_codex_job_recovery_fails_only_jobs_whose_owner_is_empty_or_dead(fake_codex, sent_notices):
    """周期の回収: 持ち主が空か死んでいる `running` のジョブは `failed(interrupted)` になり、枠が返り、終わりの通知が出る。
    持ち主が生きているジョブと枠、`queued` は残す。"""
    import json
    import uuid
    from sherpa import chat_run_journal as J
    from sherpa.store import workers as store_workers
    issued = _keyed("cj-recover", with_destination=True)
    dead_id = _submit_job(issued["key"], "持ち主が死んだ", webhook=True)
    empty_id = _submit_job(issued["key"], "持ち主が空")
    live_id = _submit_job(issued["key"], "持ち主が生きている", webhook=True)
    queued_id = _submit_job(issued["key"], "queued のまま残る")
    dead_owner, live_owner = (f"answer:test-{n}:{uuid.uuid4().hex[:6]}" for n in ("dead", "live"))
    with store._connect() as c:
        for jid, owner in ((dead_id, dead_owner), (empty_id, None), (live_id, live_owner)):
            c.execute("UPDATE codex_jobs SET status='running', started_at=now(), claimed_by=%s WHERE id=%s", (owner, jid))
            c.execute("INSERT INTO codex_job_slots (job_id) VALUES (%s)", (jid,))
    holder = store_workers.hold_liveness_lock(live_owner)
    try:
        J.recover_if_needed()
        for jid in (dead_id, empty_id):
            row = store_jobs.get_job(jid)
            assert (row["status"], row["error_code"]) == ("failed", "interrupted")
        assert store_jobs.get_job(live_id)["status"] == "running"
        assert store_jobs.get_job(queued_id)["status"] == "queued"   # 続きから実行できるよう残す
        with store._connect() as c:
            held = {r["job_id"] for r in c.execute("SELECT job_id FROM codex_job_slots WHERE job_id = ANY(%s)",
                                                   ([dead_id, empty_id, live_id],)).fetchall()}
        assert held == {live_id}
        events = [(json.loads(n["body"])["event"], json.loads(n["body"])["job_id"])
                  for n in sent_notices.deliver().of(dead_id, live_id)]
        assert events == [("codex_job.failed", dead_id)]
    finally:
        holder.close()
        store_jobs.mark_failed(live_id, error_code="codex_failed")
        store_jobs.release_slot(live_id)
        store_jobs.cancel_if_queued(queued_id)   # 後片付け


# ===== チャットとジョブの同時実行を合計で数える =====

def test_codex_job_not_dispatched_when_chat_turns_at_global_max(fake_codex):
    """チャットの未完了ターンが同時実行の上限（global）まで埋まっているとき、Codex ジョブは
    `dispatch_cycle()` を呼んでも claim されず `queued` のまま残る（取り出しが、チャットの未完了ターン＋
    実行枠の合計を DB で数える・ジョブ専用の別枠を持たない）。
    チャットの実行中ターンは本物の受付（`chat_turns.start_turn`）を通し、回答のワーカーが、合図があるまで待つだけの軽い
    `run_fn` で実行する。"""
    import _answer_loop as AL
    from sherpa import chat_turns as CT
    from sherpa import codex_jobs_worker, store
    from sherpa.store import chat_runs

    _per_user, max_global = CT.effective_limits()
    need = max(0, max_global - chat_runs.count_unfinished())
    assert need > 0, f"全体の上限が既に埋まっています（max_global={max_global}）"

    release = threading.Event()
    started = [threading.Event() for _ in range(need)]

    def _make_blocking_run(ev):
        def _run(stop_event, emit):
            ev.set()
            release.wait(timeout=30)
        return _run

    recs = []
    sfx = _sfx()
    try:
        for i, ev in enumerate(started):
            uid = f"cj-cap-filler-{i}-{sfx}"
            cid = store.create_conversation(user_id=uid, world="v1", title="cap")["id"]
            rec = AL.start_turn(uid=uid, conversation_factory=lambda cid=cid: cid,
                                run_fn_factory=lambda cid, ev=ev: _make_blocking_run(ev))
            recs.append(rec)
        for ev in started:
            assert ev.wait(timeout=5), "埋め草ターンが実行中状態になりませんでした"

        issued = _new_keys("cj-cap")[0]
        job_id = _submit_job(issued["key"], "容量上限テスト")

        codex_jobs_worker.dispatch_cycle()
        assert store_jobs.get_job(job_id)["status"] == "queued", (
            "チャットが global 上限を埋めているのにジョブが running へ進んだ（合算枠が効いていない）")

        store_jobs.cancel_if_queued(job_id)   # 後片付け
    finally:
        release.set()
        for rec in recs:
            CT.stop_turn(rec.turn_id, rec.uid)
        for rec in recs:
            assert AL.wait_done(rec.turn_id)


def test_codex_job_slot_is_held_only_while_the_job_runs(fake_codex):
    """取り出したジョブの分だけ実行枠を持ち、ジョブが終われば返す（取り出せなかった分は持たない）。"""
    from sherpa.store.db import _connect
    issued = _new_keys("cj-slot")[0]
    job_id = _submit_job(issued["key"], "実行枠テスト")
    _dispatch_and_wait(job_id)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with _connect() as c:
            held = c.execute("SELECT count(*) AS n FROM codex_job_slots").fetchone()["n"]
        if held == 0:
            break
        time.sleep(0.05)
    assert held == 0, "終わったジョブの実行枠が残っている"


# ===== 取消と完了の競合 =====

def test_codex_job_cancel_wins_race_against_late_completion(fake_codex):
    """`running` 中に取消が先に DB を確定させれば、後から届く完了処理（`mark_completed`）は
    `WHERE status='running'` に一致せず no-op になり、ジョブは `cancelled` のまま・結果（回答・出典・
    未確認項目）は保存されない。取消は実際の HTTP 経路、遅れた完了処理はワーカーが呼ぶのと同じ
    `store_jobs.mark_completed` を直接呼んで模する（DB 層の原子性の検証）。"""
    issued = _new_keys("cj-race")[0]
    job_id = _submit_job(issued["key"], "競合テスト")
    claimed = store_jobs.claim_queued_jobs(1, owner=codex_jobs_worker._owner)
    assert [j["id"] for j in claimed] == [job_id]   # running へ（ワーカーのスレッドは起こさない）

    c = _cancel(job_id, issued["key"])
    assert c.status_code == 200, c.text
    assert c.json()["status"] == "cancelled"   # DB 側の atomic UPDATE がここで先に勝つ

    store_jobs.mark_completed(job_id, answer="後から届いた回答", sources=[{"doc_id": "x.md"}],
                              unconfirmed_items=[], elapsed_ms=999)

    row = store_jobs.get_job(job_id)
    assert row["status"] == "cancelled", "取消の後に完了処理が上書きしてしまった"
    assert row["answer"] is None and row["sources"] is None, "cancelled に結果が保存されてしまった"

    rr = _result(job_id, issued["key"])
    assert rr.status_code == 409, rr.text
    assert rr.json()["status"] == "cancelled"
    assert "error_code" not in rr.json()

    c2 = _cancel(job_id, issued["key"])   # 取消要求の再試行（冪等）も状態を変えない
    assert c2.status_code == 200, c2.text
    assert c2.json()["status"] == "cancelled"
