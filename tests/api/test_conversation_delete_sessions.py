"""会話削除時の Codex resume セッション実体の削除
（`docs/archive/2026-09-21-調査台帳を文脈の外に置く.md` §4-3）。

`DELETE /conversations/{cid}` は DB 側の削除（`store.delete_conversation`・soft/hard 問わず）に
加えて `.codex-sessions/{cid}`（Codex ネイティブ resume の永続 CODEX_HOME。将来はここに退避される
`investigation/` 配下の調査台帳も含む）を即時削除する（`sherpa.deps._delete_codex_sessions_for_conversation`）。
以前は DB 行だけが消え、このディレクトリは TTL 掃除（既定30日・`api._sweep_expired_codex_sessions`）
まで残っていた（穴）。

要 Postgres。DB 不可は SKIP。
"""
from __future__ import annotations

import logging
import time

import pytest

from _common import _login, _try_init
from _test_users import register_test_uid
from sherpa import auth, deps, runtime_deps, store


def _sfx() -> str:
    return str(time.time_ns())[-13:]


def _mk_user(uid: str, password: str) -> None:
    store.upsert_user(uid, email=f"{uid}@convdel.local", display_name=uid,
                      password_hash=auth.hash_password(password), role="user", status="active")
    register_test_uid(uid)


def _session_dir(uid: str, cid: int):
    """`.codex-sessions/{cid}` の実パス（実行中プロセスが使っている `SHERPA_USERS_DIR` 基準・
    `_delete_codex_sessions_for_conversation` と同じ組み立て方）。"""
    return runtime_deps._USERS_DIR.resolve() / uid / "workspace" / ".codex-sessions" / str(cid)


def _mk_session_files(uid: str, cid: int):
    """`.codex-sessions/{cid}/sessions/x.jsonl` と `.codex-sessions/{cid}/investigation/manifest.json`
    を置く（受け入れ条件1の固定物）。"""
    d = _session_dir(uid, cid)
    (d / "sessions").mkdir(parents=True)
    (d / "sessions" / "x.jsonl").write_text('{"marker": "session"}\n')
    (d / "investigation").mkdir(parents=True)
    (d / "investigation" / "manifest.json").write_text('{"marker": "ledger"}\n')
    return d


def test_delete_conversation_removes_codex_sessions_dir():
    if not _try_init():
        pytest.skip("DB down")
    sfx = _sfx()
    uid, pw = f"convdelu{sfx}", f"ConvDelPw{sfx}"
    _mk_user(uid, pw)
    conv = store.create_conversation(user_id=uid, world="v1", title="請求機能の調査")
    cid = conv["id"]
    d = _mk_session_files(uid, cid)
    assert d.is_dir()

    c = _login(uid, pw)
    r = c.delete(f"/conversations/{cid}")

    assert r.status_code == 200, r.text
    assert not d.exists(), "会話削除で .codex-sessions/{cid} ディレクトリごと消えていない"


def test_delete_conversation_keeps_other_conversation_sessions():
    if not _try_init():
        pytest.skip("DB down")
    sfx = _sfx()
    uid, pw = f"convdelu2{sfx}", f"ConvDelPw2{sfx}"
    _mk_user(uid, pw)
    conv1 = store.create_conversation(user_id=uid, world="v1", title="会話1")
    conv2 = store.create_conversation(user_id=uid, world="v1", title="会話2")
    cid1, cid2 = conv1["id"], conv2["id"]
    d1 = _mk_session_files(uid, cid1)
    d2 = _mk_session_files(uid, cid2)

    c = _login(uid, pw)
    r = c.delete(f"/conversations/{cid1}")

    assert r.status_code == 200, r.text
    assert not d1.exists(), "削除した会話のセッションディレクトリが残っている"
    assert d2.is_dir(), "別会話のセッションディレクトリまで消してしまった（id取り違え）"


def test_delete_conversation_symlinked_session_dir_unlinks_link_not_target():
    """`.codex-sessions/{cid}` が symlink のときは辿らず——リンク自体だけ unlink し、
    参照先ディレクトリの中身には触れない。"""
    if not _try_init():
        pytest.skip("DB down")
    sfx = _sfx()
    uid, pw = f"convdelu3{sfx}", f"ConvDelPw3{sfx}"
    _mk_user(uid, pw)
    conv = store.create_conversation(user_id=uid, world="v1", title="会話3")
    cid = conv["id"]

    users_dir = runtime_deps._USERS_DIR.resolve()
    sessions_root = users_dir / uid / "workspace" / ".codex-sessions"
    sessions_root.mkdir(parents=True)
    real_target = users_dir / uid / "workspace" / "elsewhere-real-session"
    real_target.mkdir(parents=True)
    (real_target / "marker.txt").write_text("keep me\n")
    link = sessions_root / str(cid)
    link.symlink_to(real_target)

    c = _login(uid, pw)
    r = c.delete(f"/conversations/{cid}")

    assert r.status_code == 200, r.text
    assert not link.exists() and not link.is_symlink(), "symlink 自体が残っている"
    assert real_target.is_dir() and (real_target / "marker.txt").exists(), \
        "symlink のリンク先（参照先ディレクトリの中身）まで削除してしまった"


def test_delete_conversation_rmtree_failure_is_fail_open(caplog):
    """削除に失敗しても（読み取り専用等）会話削除 API 自体は成功で返す（fail-open）。

    内部関数の置換ではなく、実際に rmtree が失敗する状況を作る（`.codex-sessions` 自体を
    書込不可にし、配下の `{cid}` を rmdir できなくする）——モックは外部境界に限る
    （`docs/20-開発ハーネス.md` のテスト規範）。"""
    if not _try_init():
        pytest.skip("DB down")
    sfx = _sfx()
    uid, pw = f"convdelu4{sfx}", f"ConvDelPw4{sfx}"
    _mk_user(uid, pw)
    conv = store.create_conversation(user_id=uid, world="v1", title="会話4")
    cid = conv["id"]
    d = _mk_session_files(uid, cid)
    sessions_root = d.parent
    original_mode = sessions_root.stat().st_mode

    sessions_root.chmod(0o500)   # 書込不可＝配下の {cid} エントリを削除（rmdir）できなくする
    try:
        c = _login(uid, pw)
        with caplog.at_level(logging.WARNING, logger="sherpa"):
            r = c.delete(f"/conversations/{cid}")
    finally:
        sessions_root.chmod(original_mode)   # 後始末（他テスト・cleanup を巻き込まない）

    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True, "rmtree 失敗時も会話削除 API は成功を返すべき（fail-open）"
    if not d.exists():
        pytest.skip("この実行環境では権限チェックが効かず rmtree が成功した（root 実行等）")
    assert d.is_dir(), "rmtree 失敗時は .codex-sessions/{cid} 自体（配下は空）が残るはず"
    assert "delete_codex_sessions_for_conversation" in caplog.text, "失敗時の warning ログが出ていない"


def _add_turn_row(uid: str, cid: int, status: str) -> str:
    """会話に実行の記録を 1 行足す。`reserved`＝会話に結び付いた予約・`published`＝取り出し待ち（ほかの版＝回答のワーカーに拾われない）・ほかは状態そのまま。"""
    import uuid

    from psycopg.types.json import Json

    from sherpa.store import chat_runs
    chat_runs._ensure_table()
    turn_id = uuid.uuid4().hex
    db_status = "queued" if status in ("reserved", "published") else status
    with store._connect() as c:
        c.execute(
            "INSERT INTO chat_turn_runs (turn_id, conversation_id, conversation_ref, user_id, status, started_at, "
            "  finished_at, request, app_version, claimed_by) "
            "VALUES (%s,%s,%s,%s,%s,now(),CASE WHEN %s THEN now() END,%s,%s,%s)",
            (turn_id, cid, cid, uid, db_status, db_status not in ("queued", "running"),
             Json({"message": "q"}) if status == "published" else None, "test-not-claimed", _HOLDER))
    return turn_id


def _turn_exists(turn_id: str) -> bool:
    with store._connect() as c:
        return c.execute("SELECT 1 FROM chat_turn_runs WHERE turn_id=%s", (turn_id,)).fetchone() is not None


def _message_count(cid: int) -> int:
    with store._connect() as c:
        return c.execute("SELECT count(*) AS n FROM messages WHERE conversation_id=%s", (cid,)).fetchone()["n"]


_HOLDER = f"answer:test-convdel:{time.time_ns()}"


@pytest.fixture
def live_holder():
    """実行中の行の持ち主として生死の lock を持つ（回収が中断にしない）。"""
    from sherpa.store import workers as store_workers
    conn = store_workers.hold_liveness_lock(_HOLDER)
    yield
    conn.close()


@pytest.mark.parametrize("agent", ["codex", "simple"])
@pytest.mark.parametrize("unfinished", ["reserved", "published", "running"])
def test_delete_conversation_refused_while_turn_unfinished(unfinished, agent, live_holder):
    """終わっていないターン（予約・公開済み・実行中）がある会話の削除は、頭脳によらず 409 で、会話・メッセージ・作業フォルダを変えない。
    ターンが終わった後の削除は 200 で、会話・作業フォルダ・終わった実行の記録が消える。"""
    if not _try_init():
        pytest.skip("DB down")
    sfx = _sfx()
    uid, pw = f"convdelu5{sfx}", f"ConvDelPw5{sfx}"
    _mk_user(uid, pw)
    store.update_settings(uid, agent=agent)
    cid = store.create_conversation(user_id=uid, world="v1", title="会話5")["id"]
    store.add_message(cid, "user", "質問")
    d = _mk_session_files(uid, cid)
    turn_id = _add_turn_row(uid, cid, unfinished)

    c = _login(uid, pw)
    r = c.delete(f"/conversations/{cid}")
    assert r.status_code == 409, r.text
    assert store.owns_conversation(uid, cid) is True, "終わっていないターンがあるのに DB 行を変えた"
    assert _message_count(cid) == 1
    assert d.is_dir(), "終わっていないターンがあるのにセッションディレクトリを変えた"
    assert _turn_exists(turn_id)

    with store._connect() as conn:
        conn.execute("UPDATE chat_turn_runs SET status='completed', finished_at=now(), request=NULL "
                     "WHERE turn_id=%s", (turn_id,))
    r2 = c.delete(f"/conversations/{cid}")
    assert r2.status_code == 200, r2.text
    assert store.owns_conversation(uid, cid) is False, "終わった後の削除で DB 行が消えていない"
    assert not d.exists(), "終わった後の削除でセッションディレクトリが消えていない"
    assert not _turn_exists(turn_id), "終わった実行の記録が会話と一緒に消えていない"


def test_delete_conversation_with_only_finished_turns_deletes_them():
    """終わった行（完了・停止・失敗・中断）だけなら 200 で、終わった行も消える。"""
    if not _try_init():
        pytest.skip("DB down")
    sfx = _sfx()
    uid, pw = f"convdelu7{sfx}", f"ConvDelPw7{sfx}"
    _mk_user(uid, pw)
    cid = store.create_conversation(user_id=uid, world="v1", title="会話7")["id"]
    turn_ids = [_add_turn_row(uid, cid, s) for s in ("completed", "stopped", "failed", "interrupted")]
    r = _login(uid, pw).delete(f"/conversations/{cid}")
    assert r.status_code == 200, r.text
    assert store.owns_conversation(uid, cid) is False
    assert not any(_turn_exists(t) for t in turn_ids)


def test_delete_shared_conversation_refused_while_turn_unfinished(live_holder):
    """受領した共有が参照している会話（論理削除の道）も、終わっていないターンがあれば 409 で、論理削除の印を付けない。"""
    if not _try_init():
        pytest.skip("DB down")
    sfx = _sfx()
    uid, pw = f"convdelu8{sfx}", f"ConvDelPw8{sfx}"
    _mk_user(uid, pw)
    invitee = f"convdeli8{sfx}"
    _mk_user(invitee, f"ConvDelPwI8{sfx}")
    cid = store.create_conversation(user_id=uid, world="v1", title="会話8")["id"]
    store.add_message(cid, "user", "質問")
    sid = store.create_share(cid, uid, f"convdeltok{sfx}", None, [invitee])
    store.accept_share(sid, invitee)
    d = _mk_session_files(uid, cid)
    turn_id = _add_turn_row(uid, cid, "running")

    c = _login(uid, pw)
    r = c.delete(f"/conversations/{cid}")
    assert r.status_code == 409, r.text
    with store._connect() as conn:
        assert conn.execute("SELECT deleted_at FROM conversations WHERE id=%s", (cid,)).fetchone()["deleted_at"] is None
    assert _message_count(cid) == 1
    assert d.is_dir()

    with store._connect() as conn:
        conn.execute("UPDATE chat_turn_runs SET status='completed', finished_at=now() WHERE turn_id=%s", (turn_id,))
    r2 = c.delete(f"/conversations/{cid}")
    assert r2.status_code == 200, r2.text
    with store._connect() as conn:
        assert conn.execute("SELECT deleted_at FROM conversations WHERE id=%s", (cid,)).fetchone()["deleted_at"] is not None


def test_delete_conversation_reports_when_session_dir_cannot_be_removed(monkeypatch):
    """継続セッションを消せなかったら、会話の削除は成功でも sessions_removed:false で知らせる。"""
    if not _try_init():
        pytest.skip("DB down")
    sfx = _sfx()
    uid, pw = f"convdelu6{sfx}", f"ConvDelPw6{sfx}"
    _mk_user(uid, pw)
    cid = store.create_conversation(user_id=uid, world="v1", title="会話6")["id"]
    d = _mk_session_files(uid, cid)

    def _fail(target, base):
        raise PermissionError("denied")

    monkeypatch.setattr(deps, "_remove_codex_session_dir", _fail)
    r = _login(uid, pw).delete(f"/conversations/{cid}")
    assert r.status_code == 200, r.text
    assert r.json()["sessions_removed"] is False
    assert d.is_dir()
