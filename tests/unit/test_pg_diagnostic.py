"""PostgreSQL の動作確認は専用の行だけを使い、他の確認と競合しても上書きしない。"""
from __future__ import annotations

import uuid

import pytest

from sherpa import connectivity, store


def _run(path):
    row, = connectivity.run_checks(path=path, ids=["store_roundtrip_postgres"], settings={})
    return row


@pytest.mark.parametrize("path", ["api", "ingest"])
def test_postgres_roundtrip(path):
    row = _run(path)
    assert row["status"] == "ok"
    assert "既存の会話や利用者の権限は未確認" in row["note"]
    assert [s["label"] for s in row["stages"]] == [
        "PostgreSQL への接続", "書き込み", "読み取り", "更新", "削除", "削除後の確認", "変更の取り消し"]
    assert all(s["status"] == "ok" for s in row["stages"])
    with store._connect() as conn:
        assert conn.execute("SELECT 1 FROM worker_diagnostic WHERE kind='postgres'").fetchone() is None


def test_postgres_roundtrip_does_not_replace_an_existing_row():
    request_id = uuid.uuid4().hex
    with store._connect() as conn:
        conn.execute("INSERT INTO worker_diagnostic (kind, request_id, profile, expires) "
                     "VALUES ('postgres', %s, 'keep', now() + interval '1 minute')", (request_id,))
    try:
        row = _run("api")
        assert row["status"] == "incomplete"
        assert [s["status"] for s in row["stages"]] == ["ok", "incomplete"] + ["skipped"] * 5
        with store._connect() as conn:
            assert conn.execute("SELECT request_id, profile FROM worker_diagnostic WHERE kind='postgres'").fetchone() == {
                "request_id": request_id, "profile": "keep"}
    finally:
        with store._connect() as conn:
            conn.execute("DELETE FROM worker_diagnostic WHERE kind='postgres' AND request_id=%s", (request_id,))
