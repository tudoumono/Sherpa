"""DB 停止中に閉じた鍵を、復旧直後も受け付けない。"""
import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from sherpa.mcp_http import keys, server
from sherpa.store import mcp_keys


@pytest.fixture(autouse=True)
def isolated_journal(tmp_path, monkeypatch):
    monkeypatch.setenv("RUN_DIR", str(tmp_path))


def test_closed_token_rejected_on_recovery_before_next_issue(monkeypatch):
    now = datetime.now(timezone.utc)
    rows = {token: dict(id=n, expires_at=now + timedelta(hours=1), user_id="u", context={}, world="w")
            for n, token in enumerate(("used", "unused", "other"), 1)}
    online = True

    def lookup(token):
        if not online:
            raise OSError
        return rows.get(token)

    def pending(hashes, overflow):
        if not online:
            raise OSError
        revoked = [t for t in rows if mcp_keys.hash_key(t) in hashes]
        return {rows.pop(t)["id"] for t in revoked}, 0

    monkeypatch.setattr(mcp_keys, "lookup_key", lookup)
    monkeypatch.setattr(mcp_keys, "complete_closes", pending)
    monkeypatch.setattr(mcp_keys, "live_key_ids", lambda ids: ids & {r["id"] for r in rows.values()})
    monkeypatch.setattr(keys.path_rules, "snapshot_env", lambda world: {})
    app = server.create_app(port=8765, pool_size=0)
    reg = app.state.registry
    verifier = keys.KeyVerifier(reg)
    entry = reg.entry_for("used", 1, "session")

    async def run():
        nonlocal online
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as client:
            online = False
            assert (await client.post("/close", headers={"Host": "wrong", "Authorization": "Bearer other"})).status_code == 421
            for token in ("used", "unused"):
                response = await client.post("/close", headers={"Authorization": f"Bearer {token}"})
                assert response.status_code == 503
            assert entry.closed
            reg.sweep()
            restarted = server.create_app(port=8765, pool_size=0).state.registry
            online = True
            for token in ("used", "unused"):
                assert await verifier.verify_token(token) is None
                assert await keys.KeyVerifier(restarted).verify_token(token) is None
                assert (await client.get("/mcp", headers={"Authorization": f"Bearer {token}"})).status_code == 401
                with pytest.raises(PermissionError):
                    reg.entry_for(token, rows[token]["id"], "new")
            assert await verifier.verify_token("other") is not None
            restarted.sweep()
            assert set(rows) == {"other"}
            assert not restarted._pending_closes
            rows["new"] = dict(rows["other"], id=4)
            final = keys.KeyVerifier(server.create_app(port=8765, pool_size=0).state.registry)
            assert await final.verify_token("used") is None
            assert await final.verify_token("unused") is None
            assert await final.verify_token("other") is not None
            assert await final.verify_token("new") is not None

    asyncio.run(run())


def test_bounded_failed_close_does_not_evict_an_earlier_request(monkeypatch):
    monkeypatch.setattr(keys, "MAX_PENDING_CLOSES", 2)
    reg = keys.ContextRegistry()
    for i in range(20):
        reg.defer_close(f"fake-{i}")
    assert len(reg._pending_closes) == 2
    assert reg.denied("fake-0", 1) and reg.denied("fake-19", 20)
    monkeypatch.setattr(mcp_keys, "complete_closes", lambda hashes, overflow: (set(), 20))
    reg.sweep()
    assert reg.denied("fake-0", 1) and reg.denied("fake-19", 20)
    assert not reg.denied("fresh", 21)
    after = keys.ContextRegistry()
    assert after.denied("fake-19", 20)
    assert not after.denied("fresh", 21)


def test_close_lookup_succeeds_but_commit_fails_and_restarts(monkeypatch):
    from contextlib import contextmanager

    token = "sample-token"
    row = dict(id=7, expires_at=datetime.now(timezone.utc) + timedelta(hours=1), user_id="u")
    commits = []

    @contextmanager
    def connect(**kwargs):
        class FakeConnection:
            def execute(self, sql, params):
                assert "UPDATE mcp_keys SET revoked_at" in sql
                assert params == ([mcp_keys.hash_key(token)],)
                return self

            def fetchall(self):
                return [dict(id=7)]

        yield FakeConnection()
        if not commits:
            commits.append(False)
            raise OSError
        commits.append(True)

    monkeypatch.setattr(mcp_keys, "_ensure", lambda **kw: None)
    monkeypatch.setattr(mcp_keys, "_connect", connect)
    monkeypatch.setattr(mcp_keys, "lookup_key", lambda t: row if commits != [False, True] else None)
    monkeypatch.setattr(mcp_keys, "live_key_ids", lambda ids: set())
    app = server.create_app(port=8765, pool_size=0)
    other = keys.KeyVerifier(keys.ContextRegistry())

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as client:
            response = await client.post("/close", headers={"Authorization": f"Bearer {token}"})
            assert response.status_code == 503
        assert await other.verify_token(token) is None
        restarted = keys.ContextRegistry()
        assert token not in restarted._journal.path.read_text()
        restarted.sweep()
        assert commits == [False, True]
        assert not restarted._journal.path.exists()
        assert await keys.KeyVerifier(keys.ContextRegistry()).verify_token(token) is None

    asyncio.run(run())
