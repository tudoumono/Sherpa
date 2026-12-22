"""MCP が混雑したときの原本読取と、鍵の失効の再試行。"""
import asyncio
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from sherpa.mcp_http import limits
from sherpa.providers.codex import mcp_http_turn as turns
from sherpa.store import mcp_keys


def test_external_search_leaves_one_slot_and_rotates_users():
    async def go():
        gate = limits.FairGate(2)
        assert await gate.acquire("first", 1, external=True)
        order = []

        async def search(user, number):
            assert await gate.acquire(user, 1, external=True)
            order.append(number)
            gate.release(external=True)

        tasks = [asyncio.create_task(search(u, i)) for u, i in (("a", 1), ("a", 2), ("b", 3))]
        await asyncio.sleep(0)
        assert await gate.acquire("reader", 0.1)
        assert gate.running == 2 and not order
        assert not await gate.acquire("other", 0.01)
        gate.release(external=True)
        await asyncio.gather(*tasks)
        assert order == [1, 3, 2]
        gate.release()
        assert gate.running == 0

    asyncio.run(go())


def test_cancel_granted_search_returns_slot_even_with_one_worker():
    async def go():
        gate = limits.FairGate(1)
        assert await gate.acquire("reader", 1)
        waiting = asyncio.create_task(gate.acquire("search", 1, external=True))
        await asyncio.sleep(0)
        gate.release()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert gate.running == 0
        assert await gate.acquire("another", 0.1, external=True)
        gate.release(external=True)

    asyncio.run(go())


def test_failed_close_and_revoke_retries_hash_after_recovery(monkeypatch, caplog):
    key = "fixture-placeholder"
    st = SimpleNamespace(_mcp_http=turns.HttpTurn(turns.STATE_HTTP, 1, key), turn_uid="t",
                         popen_env={turns.KEY_ENV: key})
    calls = []

    def failed(*args):
        raise OSError(key)

    @contextmanager
    def connect(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise OSError(key)
        yield SimpleNamespace(execute=lambda sql, params: calls.append(params))

    monkeypatch.setattr(turns, "_request", failed)
    monkeypatch.setattr(mcp_keys, "revoke_key", failed)
    monkeypatch.setattr(mcp_keys, "_pending_revocations", set())
    monkeypatch.setattr(mcp_keys, "_ensure", lambda **kw: None)
    monkeypatch.setattr(mcp_keys, "_connect", connect)
    turns.finish_turn(st)
    assert turns.KEY_ENV not in st.popen_env and st._mcp_http.key is None
    assert key not in caplog.text
    assert mcp_keys._pending_revocations == {mcp_keys.hash_key(key)}
    turns.finish_turn(st)
    assert calls[-1] == ([mcp_keys.hash_key(key)],)
    assert not mcp_keys._pending_revocations
    turns.finish_turn(st)
    assert len(calls) == 3
