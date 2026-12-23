"""実 Neo4j への中継を固まらせて戻す往復。要 Neo4j（不達なら skip）。"""
from __future__ import annotations

import socket
import threading
import time

import pytest

from sherpa import graph_connection, scope_sel, tool_dispatch
from sherpa.ingest import world_neo4j


class _Relay:
    """Neo4j への中継。`frozen` の間はつながるが、データを通さない。"""

    def __init__(self, target):
        self.target, self.frozen, self.accepted = target, False, 0
        self.server = socket.create_server(("127.0.0.1", 0))
        self.uri = f"bolt://127.0.0.1:{self.server.getsockname()[1]}"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            self.accepted += 1
            upstream = socket.create_connection(self.target)
            for a, b in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pump, args=(a, b), daemon=True).start()

    def _pump(self, source, sink):
        try:
            while data := source.recv(65536):
                while self.frozen:
                    time.sleep(0.02)
                sink.sendall(data)
        except OSError:
            pass
        finally:
            source.close()
            sink.close()


@pytest.fixture
def relay(monkeypatch):
    uri = world_neo4j._env()["uri"]
    host, _, port = uri.split("://", 1)[1].partition(":")
    target = (host, int(port or 7687))
    try:
        socket.create_connection(target, timeout=2).close()
    except OSError as exc:
        pytest.skip(f"Neo4j down: {exc}")
    relay = _Relay(target)
    monkeypatch.setenv("NEO4J_URI", relay.uri)
    monkeypatch.setattr(graph_connection, "_rest_until", {})
    yield relay
    relay.server.close()


def _resolve():
    started = time.monotonic()
    result = tool_dispatch.run_tool("graph_resolve", {"name": "X"}, "outage_no_such_world", scope_sel.ALL)[0]
    return result, time.monotonic() - started


@pytest.mark.slow
def test_frozen_neo4j_costs_seconds_once_and_recovers_after_the_rest(relay):
    assert "error_code" not in _resolve()[0]
    relay.frozen = True
    result, elapsed = _resolve()
    assert result["error_code"] == "graph_unavailable" and result["coverage"]["complete"] is False and elapsed < 5
    accepted = relay.accepted
    result, elapsed = _resolve()
    assert result["error_code"] == "graph_unavailable" and elapsed < 0.5 and relay.accepted == accepted
    relay.frozen = False
    assert _resolve()[0]["error_code"] == "graph_unavailable"      # 休みの間は、戻っていてもつなぎに行かない
    graph_connection._rest_until[relay.uri] = time.monotonic()     # 休みの期間が過ぎた
    for _ in range(2):
        result, _ = _resolve()
        assert "error_code" not in result and result["candidates"] == []


@pytest.mark.slow
def test_a_query_longer_than_the_connection_limit_is_not_cut(relay, monkeypatch):
    monkeypatch.setattr(graph_connection, "CONNECT_SEC", 0.5)
    driver = graph_connection.open_driver()
    try:
        with driver.session() as session:
            started = time.monotonic()
            session.run("UNWIND range(1, 60000000) AS i RETURN sum(i * i % 7) AS total").single()
            assert time.monotonic() - started > 0.5
    finally:
        driver.close()
