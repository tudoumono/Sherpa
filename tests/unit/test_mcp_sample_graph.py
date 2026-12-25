"""架空グラフの照合と失敗時の後片付け。"""
from unittest.mock import MagicMock

import pytest
from neo4j import GraphDatabase

from sherpa import mcp_sample_graph
from sherpa.connectivity_tools import _Call, _Ng

_WORLD = "mcpcheck" + "a" * 32


@pytest.fixture
def database(monkeypatch):
    driver = MagicMock()
    monkeypatch.setattr(GraphDatabase, "driver", driver)
    db = driver.return_value.__enter__.return_value.session.return_value.__enter__.return_value
    counters = db.run.return_value.consume.return_value.counters
    counters.nodes_deleted = 3
    counters.relationships_deleted = 1
    return db


def _response():
    return {"start": {"canonical_id": _WORLD + ":Callee"},
            "impact": [{"canonical_id": _WORLD + ":Caller", "distance": 1, "via": ["INVOKES"]}]}


def _assert_cleanup(database):
    create, delete = database.run.call_args_list
    assert create.kwargs["world"] == _WORLD
    assert delete.kwargs == {"world": _WORLD, "key": create.kwargs["key"]}
    assert "DETACH DELETE" in str(delete.args[0])
    assert str(delete.args[0]).count("world_id:$world, mcp_check:$key") == 2


def test_known_caller(database):
    session = MagicMock()
    session.call.return_value = _Call(True, None, _response())
    mcp_sample_graph.check(session, _WORLD)
    session.call.assert_called_once_with("graph_impact", {"canonical_id": _WORLD + ":Callee",
                                                         "depth": 1, "flow_depth": 0, "evidence_limit": 0})
    _assert_cleanup(database)


@pytest.mark.parametrize("change", [
    {"impact": []},
    {"impact": _response()["impact"] + [{"canonical_id": "extra"}]},
    {"transfer": {"has_more": True}},
    {"impact": [{"canonical_id": "other", "distance": 1, "via": ["INVOKES"]}]},
    {"start": {"canonical_id": "other"}},
    {"coverage": {"limits": [{"kind": "timeout"}]}},
    {"error_code": "graph_unavailable"},
])
def test_invalid_or_partial_response(database, change):
    session = MagicMock()
    session.call.return_value = _Call(True, None, {**_response(), **change})
    with pytest.raises(_Ng, match="確認用グラフ"):
        mcp_sample_graph.check(session, _WORLD)
    _assert_cleanup(database)


@pytest.mark.parametrize("write_failed", [True, False])
def test_cleanup_after_timeout(database, write_failed):
    session = MagicMock()
    if write_failed:
        database.run.side_effect = [TimeoutError(), MagicMock()]
    else:
        session.call.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        mcp_sample_graph.check(session, _WORLD)
    _assert_cleanup(database)


def test_refuse_regular_world(database):
    with pytest.raises(_Ng, match="確認専用"):
        mcp_sample_graph.check(MagicMock(), "registered")
    database.run.assert_not_called()


def test_incomplete_cleanup_is_reported(database):
    session = MagicMock()
    session.call.return_value = _Call(True, None, _response())
    database.run.return_value.consume.return_value.counters.nodes_deleted = 2
    with pytest.raises(_Ng, match="削除件数"):
        mcp_sample_graph.check(session, _WORLD)
