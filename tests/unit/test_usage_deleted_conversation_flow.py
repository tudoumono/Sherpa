"""会話の削除が利用量の合計の行を書く順番と、書けないときに会話を消さないこと（DB の手前の偽の接続で確かめる）。

DB を使う確かめ（合計が減らない・二重にならない）は tests/api/test_usage_deleted_conversations.py。
"""
from __future__ import annotations

import contextlib
import re

import pytest

from sherpa import metering
from sherpa.store import chat_runs, conversations, usage_deleted
from sherpa.store.schema_metrics import METRICS_SCHEMA
from sherpa.store.usage_agg import turn_sql, vocab

pytestmark = pytest.mark.unit


class _Result:
    def __init__(self, row=None, rows=(), rowcount=1):
        self._row, self._rows, self.rowcount = row, list(rows), rowcount

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows


class _Conn:
    """削除の中で流れる文を順に記録する偽の接続。`fail_on` に当たる文で例外を出す。"""

    def __init__(self, *, owner: str, live_wrapper: bool, fail_on: str | None = None):
        self.sql: list[str] = []
        self.rolled_back = False
        self._owner, self._live_wrapper, self._fail_on = owner, live_wrapper, fail_on

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *exc):
        self.rolled_back = exc_type is not None
        return False

    def transaction(self):
        return contextlib.nullcontext()

    def execute(self, sql, params=None):
        text = " ".join(sql.split())
        self.sql.append(text)
        if self._fail_on and self._fail_on in text:
            raise RuntimeError("書けない")
        if "FOR UPDATE" in text:
            return _Result({"id": 7, "user_id": self._owner})
        if "origin='received_share'" in text:
            return _Result({"1": 1} if self._live_wrapper else None)
        return _Result()


@pytest.fixture
def fake_db(monkeypatch):
    def make(**kw):
        conn = _Conn(**kw)
        monkeypatch.setattr(conversations, "_connect", lambda: conn)
        monkeypatch.setattr(conversations, "_ensure", lambda: None)
        monkeypatch.setattr(chat_runs, "_ensure_table", lambda: None)
        monkeypatch.setattr(chat_runs, "_lock_admission", lambda c: None)
        monkeypatch.setattr(chat_runs, "has_unfinished_of_conversation", lambda c, cid: False)
        monkeypatch.setattr(chat_runs, "delete_finished_of_conversation", lambda c, cid: None)
        return conn
    return make


def _index(sql: list[str], head: str) -> int:
    return next(i for i, s in enumerate(sql) if s.startswith(head))


def test_physical_delete_writes_the_usage_total_before_the_cascade(fake_db):
    conn = fake_db(owner="架空の利用者", live_wrapper=False)
    assert conversations.delete_conversation(7, "架空の利用者") is True
    assert _index(conn.sql, "INSERT INTO usage_events") < _index(conn.sql, "DELETE FROM conversations")


def test_delete_fails_and_keeps_the_conversation_when_the_total_cannot_be_written(fake_db):
    conn = fake_db(owner="架空の利用者", live_wrapper=False, fail_on="INSERT INTO usage_events")
    with pytest.raises(RuntimeError):
        conversations.delete_conversation(7, "架空の利用者")
    assert conn.rolled_back
    assert not any(s.startswith("DELETE FROM conversations") for s in conn.sql)


def test_a_turn_row_that_cannot_be_filled_does_not_block_the_delete(fake_db, monkeypatch):
    conn = fake_db(owner="架空の利用者", live_wrapper=False)
    old = {"id": 3, "created_at": None, "lens": "qa", "personal": False, "answer": {"usage": {}}}
    real_execute = conn.execute

    def execute(sql, params=None):
        res = real_execute(sql, params)
        return _Result(rows=[old]) if "LEFT JOIN turn_metrics tm ON tm.message_id = m.id" in sql else res

    monkeypatch.setattr(conn, "execute", execute)

    def boom(*a, **kw):
        raise RuntimeError("埋められない")

    monkeypatch.setattr(usage_deleted.turn_metrics, "upsert", boom)
    assert conversations.delete_conversation(7, "架空の利用者") is True
    assert _index(conn.sql, "INSERT INTO usage_events") < _index(conn.sql, "DELETE FROM conversations")


def test_soft_delete_does_not_copy_the_usage(fake_db):
    conn = fake_db(owner="架空の利用者", live_wrapper=True)
    conversations.delete_conversation(7, "架空の利用者")
    assert not any("usage_events" in s for s in conn.sql)
    assert any(s.startswith("UPDATE conversations SET deleted_at") for s in conn.sql)


def test_someone_elses_conversation_writes_no_usage_total(fake_db):
    conn = fake_db(owner="架空の持ち主", live_wrapper=False)
    conversations.delete_conversation(7, "架空の別の利用者")
    assert not any("usage_events" in s for s in conn.sql)


def test_usage_total_keeps_no_conversation_number_title_or_world():
    sql = " ".join(turn_sql._deleted_chat_usage_insert_sql().split())
    cols = re.match(r"INSERT INTO usage_events \(([^)]*)\)", sql).group(1)
    names = {c.strip() for c in cols.split(",")}
    assert names == {"ts", "kind", "provider", "model", "input_tokens", "cached_input_tokens",
                     "cache_write_tokens", "output_tokens", "reasoning_output_tokens", "calls", "user_id"}
    assert "GROUP BY day, user_id, provider, model, (cache_write_tokens IS NULL)" in sql
    assert "time '12:00') AT TIME ZONE 'Asia/Tokyo'" in sql


def test_deleted_total_and_token_aggregation_count_turns_the_same_way():
    """消すときの合計とトークンの集計は、同じターンの選び方（最初の返答・トークンあり・自分名義・写しを除く）を使う。"""
    pick = turn_sql._token_turns_sql("{where}").split("{where}")
    deleted = turn_sql._deleted_chat_usage_insert_sql()
    assert pick[0] in deleted and pick[1] in deleted
    seen: list[str] = []

    class _C:
        def execute(self, sql, params=None):
            seen.append(sql)

    turn_sql._build_usage_tokens(_C(), "s", "e")
    assert pick[0] in seen[-1] and pick[1] in seen[-1]
    assert "c.origin = 'own'" in pick[0] and turn_sql._NOT_FORK_COPY in pick[0]
    assert "deleted_at" not in pick[0]


def test_retired_intent_rows_are_kept_and_readable():
    assert not any(re.search(r"DELETE\s+FROM\s+usage_events", s, re.IGNORECASE) for s in METRICS_SCHEMA)
    assert "intent" in metering.KINDS and vocab._DELETED_CHAT_KIND in metering.KINDS
