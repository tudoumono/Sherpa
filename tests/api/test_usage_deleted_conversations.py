"""会話を消しても、トークンと回数の合計（全体・モデル別・利用者別・日別・用途別）が減らないこと。

使われていない過去の週（`_usage_seed.pick_week`）に、ふつうの会話・共有を受け取った人がいる会話・共有から続けた会話・
返答が 2 つある質問・トークンの無い返答・集計の行が無い古い返答・キャッシュ書き込みの不明と既知を置き、
消す前と後の `usage_stats()["tokens"]` を比べる。

要 Postgres。DB 不可は SKIP。
"""
from __future__ import annotations

import hashlib
import time
from datetime import UTC, datetime, timedelta

import _usage_seed as us
import psycopg
import pytest
from _common import _try_init
from _test_users import register_test_uid

from sherpa import auth, store
from sherpa.store import turn_metrics
from sherpa.store.usage_agg import turn_sql

_KIND = "chat-deleted"


@pytest.fixture(autouse=True)
def _db():
    _try_init()


def _sfx() -> str:
    return str(time.time_ns())[-13:]


def _answer(provider: str, model: str, tokens, cache_write=None) -> dict:
    return {"headline": "架空の回答", "sources": [], "usage": us._usage(provider, model, None, tokens, cache_write)}


class _Week:
    """使われていない週を取り、そこへ会話を置く。置き終えるまで、ほかの仕込みを待たせる。"""

    def __init__(self, sfx: str):
        self.sfx = sfx
        self.uids = [f"deltok{who}{sfx}" for who in "ab"]
        self.models = {k: f"架空のモデル{k}-{sfx}" for k in "ABCD"}
        self.cids: list[int] = []
        self._times: list[tuple[int, datetime]] = []
        self.base: datetime | None = None

    def users(self) -> None:
        for uid in self.uids:
            store.upsert_user(uid, email=f"{uid}@deltok.local", display_name=uid,
                              password_hash=auth.hash_password("Del-Tok-Pw!9"), role="user", status="active")
            register_test_uid(uid)

    def conv(self, who: int) -> int:
        cid = store.create_conversation(user_id=self.uids[who], world="架空の資料フォルダ", title="架空の題名")["id"]
        self.cids.append(cid)
        return cid

    def turn(self, cid: int, at: timedelta, *answers: dict | None) -> None:
        q = store.add_message(cid, "user", "架空の質問")["id"]
        self._times.append((q, self.base + at))
        for i, a in enumerate(answers):
            m = store.add_message(cid, "assistant", "架空の回答", lens="qa", answer=a)["id"]
            self._times.append((m, self.base + at + timedelta(seconds=20 + i)))

    def place(self) -> None:
        with psycopg.connect(us._dsn()) as c:
            for mid, at in self._times:
                c.execute("UPDATE messages SET created_at=%s WHERE id=%s", (at, mid))
        self._times.clear()

    def tokens(self) -> dict:
        got = store.usage_stats(time_from=self.base.isoformat(), time_to=(self.base + timedelta(days=7)).isoformat())
        t = got["tokens"]
        return {"totals": t["totals"], "by_model": t["by_model"], "by_user": t["by_user"], "daily": t["daily"],
                "by_kind": [r for r in t["by_kind"] if r["kind"] == "chat"],
                "by_user_kind": [r for r in t["by_user_kind"] if r["kind"] == "chat"]}

    def cleanup(self) -> None:
        with psycopg.connect(us._dsn(), autocommit=True) as c:
            c.execute("DELETE FROM usage_events WHERE user_id = ANY(%s)", (self.uids,))
            c.execute("DELETE FROM conversations WHERE id = ANY(%s) OR user_id = ANY(%s)", (self.cids, self.uids))


def _model_row(tokens: dict, model: str) -> dict | None:
    return next((r for r in tokens["by_model"] if r["model"] == model), None)


def _deleted_rows(uids: list[str]) -> list[dict]:
    with psycopg.connect(us._dsn()) as c:
        c.row_factory = psycopg.rows.dict_row
        return c.execute("SELECT * FROM usage_events WHERE kind=%s AND user_id = ANY(%s) ORDER BY id",
                         (_KIND, uids)).fetchall()


def test_deleting_conversations_keeps_token_totals():
    w = _Week(_sfx())
    w.users()
    A, B, C, D = (w.models[k] for k in "ABCD")
    with psycopg.connect(us._dsn(), autocommit=True) as lock:
        lock.execute("SELECT pg_advisory_lock(%s)", (us._WEEK_LOCK_KEY,))
        try:
            w.base = us.pick_week(lock)
            # ① ふつうの会話: 返答が 2 つある質問・トークンの無い返答・集計の行が無い古い返答・別の日の質問
            plain = w.conv(0)
            w.turn(plain, timedelta(hours=10), _answer("openai", A, (100, 10, 20, 5), 0),
                   _answer("openai", A, (999, 0, 999, 0), 0))
            w.turn(plain, timedelta(hours=11), {"headline": "架空の回答", "sources": []})
            w.turn(plain, timedelta(hours=12), _answer("openai", A, (40, 0, 4, 0), 1))
            w.turn(plain, timedelta(days=2, hours=9), _answer("ollama", C, (7, 0, 1, 0)))
            # ② キャッシュ書き込みが不明の回答 10 回
            unknown = w.conv(1)
            for i in range(10):
                w.turn(unknown, timedelta(days=1, minutes=i), _answer("openai", B, (10, 0, 1, 0)))
            # ③ 不明と既知が混ざる会話
            mixed = w.conv(1)
            for i, cw in enumerate((3, None, 5, None, 0)):
                w.turn(mixed, timedelta(days=1, hours=5, minutes=i), _answer("openai", B, (20, 2, 2, 0), cw))
            # ④ 共有を受け取った人がいる会話
            shared = w.conv(0)
            w.turn(shared, timedelta(days=3, hours=9),
                   {"headline": "架空の回答", "sources": [],
                    "activity": us._activity(("parent", (300, 30, 30, 3), None))})
            w.place()
        finally:
            lock.execute("SELECT pg_advisory_unlock(%s)", (us._WEEK_LOCK_KEY,))
    try:
        before = w.tokens()
        assert _model_row(before, B)["turns"] == 15 and _model_row(before, B)["cache_write_unknown"] == 12

        # ⑤ 共有から続ける（写しは数えない・続けた後の本人の質問だけ数える）
        th = hashlib.sha256(f"deltok-{w.sfx}".encode()).hexdigest()
        sid = store.create_share(shared, w.uids[0], th, datetime.now(UTC) + timedelta(days=7), [w.uids[1]])
        wid = store.accept_share(sid, w.uids[1])
        forked = store.fork_received_share(w.uids[1], wid)
        w.cids.append(forked)
        forked_at = w.base + timedelta(days=4)
        with psycopg.connect(us._dsn()) as c:
            c.execute("UPDATE conversations SET forked_at=%s WHERE id=%s", (forked_at, forked))
            c.execute("UPDATE messages SET created_at=%s WHERE conversation_id=%s", (forked_at, forked))
            c.row_factory = psycopg.rows.dict_row
            for r in c.execute("SELECT id, created_at, lens, personal, answer FROM messages "
                               "WHERE conversation_id=%s AND role='assistant'", (forked,)).fetchall():
                turn_metrics.upsert(c, message_id=r["id"], conversation_id=forked, created_at=r["created_at"],
                                    lens=r["lens"], personal=r["personal"], answer=r["answer"])
        w.turn(forked, timedelta(days=4, hours=1), _answer("openai", D, (6, 0, 2, 0), 0))
        w.place()
        after_fork = w.tokens()
        assert _model_row(after_fork, D)["turns"] == 1
        assert [r for r in after_fork["by_model"] if r["model"] != D] == before["by_model"]

        # ⑥ 集計の行が欠けた古い返答を作ってから消す（物理削除 4 つ・共有を受け取った人がいる会話は消した印だけ）
        with psycopg.connect(us._dsn()) as c:
            old = c.execute("SELECT id FROM messages WHERE conversation_id=%s AND role='assistant' "
                            "ORDER BY id", (plain,)).fetchall()[-2][0]
            c.execute("DELETE FROM turn_metrics WHERE message_id=%s", (old,))
        for cid, who in ((plain, 0), (unknown, 1), (mixed, 1), (shared, 0), (forked, 1)):
            assert store.delete_conversation(cid, w.uids[who]) is True
        assert w.tokens() == after_fork
        rows = _deleted_rows(w.uids)
        assert rows and all(r["conversation_id"] is None and r["world"] is None and r["meta"] is None
                            for r in rows)
        assert {r["ts"].astimezone(us.JST).hour for r in rows} == {12}
        assert sum(r["calls"] for r in rows if r["model"] == B and r["cache_write_tokens"] is None) == 12
        with psycopg.connect(us._dsn()) as c:
            left = c.execute("SELECT COUNT(*) FROM messages WHERE conversation_id = ANY(%s)",
                             ([plain, unknown, mixed, forked],)).fetchone()[0]
        assert left == 0

        # ⑦ 共有が終わってから、もう一度消しても二重にならない
        assert store.delete_conversation(wid, w.uids[1]) is True
        n_rows = len(_deleted_rows(w.uids))
        assert store.delete_conversation(shared, w.uids[0]) is True
        assert len(_deleted_rows(w.uids)) == n_rows + 1
        assert w.tokens() == after_fork

        # ⑧ 無効にした利用者の分も残る
        store.upsert_user(w.uids[0], email=f"{w.uids[0]}@deltok.local", display_name=w.uids[0], role="user",
                          status="disabled")
        assert w.tokens() == after_fork
    finally:
        w.cleanup()


def test_delete_keeps_the_conversation_when_the_total_cannot_be_written(monkeypatch):
    w = _Week(_sfx())
    w.users()
    w.base = datetime(1976, 1, 5, tzinfo=us.JST)
    cid = w.conv(0)
    w.turn(cid, timedelta(hours=1), _answer("openai", w.models["A"], (5, 0, 1, 0), 0))
    try:
        monkeypatch.setattr(turn_sql, "_deleted_chat_usage_insert_sql",
                            lambda: "INSERT INTO usage_events (no_such_column) VALUES (%s, %s)")
        with pytest.raises(psycopg.Error):
            store.delete_conversation(cid, w.uids[0])
        with psycopg.connect(us._dsn()) as c:
            assert c.execute("SELECT COUNT(*) FROM messages WHERE conversation_id=%s", (cid,)).fetchone()[0] == 2
        assert _deleted_rows(w.uids) == []
    finally:
        w.cleanup()
