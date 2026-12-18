"""退役した計測の種類（`usage_events.kind='intent'`＝依頼の仕分け）の行を、起動時の移行（`init_schema`）が消さず、利用統計の合計に入る実 DB テスト。

何度起動しても同じ結果になる。

要 Postgres（`sherpa_test` 分離DB）。DB 不可は SKIP（`tests/unit/test_schema_retired_columns.py` と同じ流儀）。
"""
from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest

from sherpa import store


def _try_init() -> None:
    try:
        store.init_schema()
    except Exception as e:
        pytest.skip(f"DB down: {e}")


def _kinds_of(models: list[str]) -> list[tuple[str, str]]:
    with store._connect() as c:
        rows = c.execute("SELECT kind, model FROM usage_events WHERE model = ANY(%s) ORDER BY kind, model",
                         (models,)).fetchall()
    return [(r["kind"], r["model"]) for r in rows]


def test_migration_keeps_retired_intent_rows_and_counts_them():
    _try_init()
    sfx = str(time.time_ns())[-13:]
    m_intent, m_vlm = f"test-model-retired-intent-{sfx}", f"test-model-kept-vlm-{sfx}"
    models = [m_intent, m_vlm]
    at = datetime(1975, 1, 1, tzinfo=UTC) + timedelta(seconds=int(sfx) % 10_000_000)
    try:
        store.add_usage_event(kind="intent", provider="openai", model=m_intent, input_tokens=7, output_tokens=3,
                              ts=at)
        store.add_usage_event(kind="vlm", provider="ollama", model=m_vlm, input_tokens=2, output_tokens=1, ts=at)
        for _ in range(2):
            store.init_schema()
            assert _kinds_of(models) == [("intent", m_intent), ("vlm", m_vlm)]
        stats = store.usage_stats(time_from=at.isoformat(), time_to=(at + timedelta(seconds=1)).isoformat())
        rows = [r for r in stats["tokens"]["by_kind"] if r["model"] == m_intent]
        assert [(r["kind"], r["calls"], r["input"], r["output"]) for r in rows] == [("intent", 1, 7, 3)]
    finally:
        with store._connect() as c:
            c.execute("DELETE FROM usage_events WHERE model = ANY(%s)", (models,))
