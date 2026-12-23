"""応答しない Neo4j で、グラフを読む経路が短い時間で「使えない」を返し、続けてはつなぎに行かず、復旧後に戻ること。"""
from __future__ import annotations

import socket
import threading
import time
from types import SimpleNamespace

import pytest
from neo4j import GraphDatabase
from neo4j.exceptions import AuthError, ConnectionAcquisitionTimeoutError, ServiceUnavailable, TransientError

from sherpa import graph_connection, mcp_context, runtime_deps, scope_sel, tool_dispatch
from sherpa.ingest import world_neo4j_sources
from sherpa.parts.read import fused_search


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(graph_connection, "_rest_until", {})
    monkeypatch.setattr(graph_connection, "CONNECT_SEC", 0.4)
    monkeypatch.setattr(world_neo4j_sources, "graph_withheld", lambda world, sp: False)
    yield
    runtime_deps.close_neo4j_driver()


@pytest.fixture
def silent(monkeypatch):
    """つながるが何も返さない接続先。受けた接続を並べて返す。"""
    accepted = []
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(50)

        def loop():
            while True:
                try:
                    accepted.append(server.accept()[0])
                except OSError:
                    return

        threading.Thread(target=loop, daemon=True).start()
        monkeypatch.setenv("NEO4J_URI", f"bolt://127.0.0.1:{server.getsockname()[1]}")
        yield accepted
        for conn in accepted:
            conn.close()


def _tool(name, args, **kw):
    return tool_dispatch.run_tool(name, args, "w", scope_sel.ALL, **kw)[0].get("error_code")


def _hints():
    with runtime_deps.neo4j_session() as session:
        try:
            session.run("RETURN 1")
        except ServiceUnavailable:
            return "graph_unavailable"


_PATHS = {
    "resolve": lambda: _tool("graph_resolve", {"name": "X"}),
    "impact": lambda: _tool("graph_impact", {"canonical_id": "module:w:a.cbl#X"}),
    "neighbors": lambda: _tool("graph_neighbors", {"name": "X"}),
    "neighbors_plain": lambda: _tool("graph_neighbors", {"name": "X"}, graph_only=True),
    "fused": lambda: fused_search._search_graph("w", "X", scope_sel.ALL, 5)[1].detail,
    "hints": _hints,
}


def _timed(call):
    started = time.monotonic()
    return call(), time.monotonic() - started


@pytest.mark.parametrize("path", _PATHS)
def test_silent_server_is_given_up_quickly_then_left_alone(silent, path, monkeypatch):
    monkeypatch.setattr("sherpa.lens_service.grep_search", lambda *a, **kw: [])
    call = _PATHS[path]
    result, elapsed = _timed(call)
    assert result == "graph_unavailable" and 0.2 < elapsed < 3 and silent
    tried = len(silent)
    result, elapsed = _timed(call)
    assert result == "graph_unavailable" and elapsed < 0.3 and len(silent) == tried


def _driver(monkeypatch, outcome):
    """接続の確かめが `outcome()` になる driver。確かめた回数を返す。"""
    tried = []

    def verify():
        tried.append(1)
        error = outcome()
        if error:
            raise error

    monkeypatch.setattr(GraphDatabase, "driver", lambda uri, **kw: SimpleNamespace(verify_connectivity=verify, close=lambda: None))
    return tried


def test_connection_is_tried_again_after_the_rest_and_stays_usable(monkeypatch):
    state = {"error": ServiceUnavailable("down")}
    tried = _driver(monkeypatch, lambda: state["error"])
    now = [1000.0]
    monkeypatch.setattr(graph_connection.time, "monotonic", lambda: now[0])
    for _ in range(3):
        with pytest.raises(ServiceUnavailable):
            graph_connection.open_driver()
    assert len(tried) == 1
    state["error"] = None
    now[0] += graph_connection.REST_SEC - 1
    with pytest.raises(ServiceUnavailable):
        graph_connection.open_driver()
    now[0] += 2
    for _ in range(2):
        graph_connection.open_driver()
    assert len(tried) == 3


def test_admin_check_connects_during_the_rest_and_success_ends_it(monkeypatch):
    state = {"error": ServiceUnavailable("down")}
    tried = _driver(monkeypatch, lambda: state["error"])
    with pytest.raises(ServiceUnavailable):
        graph_connection.open_driver()
    state["error"] = None
    with mcp_context.use(mcp_context.McpContext({mcp_context.CHECK_PAID_ENV: "0"})):
        graph_connection.open_driver()
    graph_connection.open_driver()
    assert len(tried) == 3


@pytest.mark.parametrize("error", [AuthError("bad"), TransientError("busy")])
def test_other_failures_do_not_rest(monkeypatch, error):
    tried = _driver(monkeypatch, lambda: error)
    for _ in range(2):
        with pytest.raises(type(error)):
            graph_connection.open_driver()
    assert len(tried) == 2


def test_waiting_for_a_shared_connection_does_not_rest(monkeypatch):
    tried = _driver(monkeypatch, lambda: ConnectionAcquisitionTimeoutError("full"))
    driver = GraphDatabase.driver("bolt://x")
    for _ in range(2):
        with pytest.raises(ConnectionAcquisitionTimeoutError):
            graph_connection.verify(driver, "bolt://x")
    assert len(tried) == 2


def test_failed_admin_check_does_not_delay_chat(monkeypatch):
    state = {"error": ServiceUnavailable("down")}
    tried = _driver(monkeypatch, lambda: state["error"])
    with mcp_context.use(mcp_context.McpContext({mcp_context.CHECK_PAID_ENV: "0"})):
        with pytest.raises(ServiceUnavailable):
            graph_connection.open_driver()
    state["error"] = None
    graph_connection.open_driver()
    assert len(tried) == 2
