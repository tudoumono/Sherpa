"""管理画面で資料がない場合も接続確認を続ける。"""
from unittest.mock import MagicMock

import neo4j
import pytest
from test_connectivity_tools import fake

from sherpa import connectivity_tools as ct
from sherpa import ops_search_checks as checks
from sherpa import search_diagnostics as sd
from sherpa import store
from sherpa.publication import state


@pytest.mark.parametrize("mode", [None, "down", "tools/list"])
def test_unregistered_checks_connections_without_calling_data_tools(fake, monkeypatch, mode):
    monkeypatch.setattr(checks.worlds, "discover_world_ids", list)
    monkeypatch.setattr(checks.worlds, "discover_fs_world_ids_strict", list)
    monkeypatch.setattr(store, "list_worlds_db", list)
    monkeypatch.setattr(store, "get_world_status_row", lambda world: None)
    monkeypatch.setattr(state, "read", lambda world: None)
    request = MagicMock(return_value={"version": {"number": "8"}})
    driver = MagicMock()
    monkeypatch.setattr(sd.base, "_req", request)
    monkeypatch.setattr(neo4j.GraphDatabase, "driver", driver)
    fake.cfg["mode"] = mode
    rows = {row["id"]: row for row in checks.run([cid for cid, _ in ct.ROWS], True, "admin")}
    assert not fake.calls()
    request.assert_called_once_with("GET", "/", timeout=3)
    driver.return_value.__enter__.return_value.verify_connectivity.assert_called_once()
    assert rows.pop("tools_list")["status"] == ("incomplete" if mode else "ok")
    for row in rows.values():
        assert row["status"] == ("incomplete" if mode else "skipped")
        assert ("未登録" in row["reason"]) == (mode is None)
    for cid in ("tools_es", "tools_graph"):
        assert [s["status"] for s in rows[cid]["stages"][:2]] == ["ok", "ok"]


@pytest.mark.parametrize("count,other,status", [(0, None, "skipped"), (1, None, "ng"), (0, {"node": 1}, "ng")])
def test_registered_empty_storage_requires_empty_ledger(fake, monkeypatch, tmp_path, count, other, status):
    monkeypatch.setattr(checks.worlds, "discover_world_ids", lambda: ["sample"])
    monkeypatch.setattr(checks.worlds, "world_dir", lambda world: tmp_path)
    monkeypatch.setattr(store, "list_worlds_db", lambda: [{"world_id": "sample"}])
    monkeypatch.setattr(store, "get_world_status_row", lambda world: None)
    monkeypatch.setattr(store, "ledger_stamp", lambda world: (count, None))
    monkeypatch.setattr(state, "read", lambda world: None)
    driver = MagicMock()
    run = driver.return_value.__enter__.return_value.session.return_value.__enter__.return_value.run
    run.return_value.single.side_effect = [None, other]
    monkeypatch.setattr(neo4j.GraphDatabase, "driver", driver)
    empty = {"hits": {"total": {"value": 0}}, "_shards": {"failed": 0}, "timed_out": False}
    monkeypatch.setattr(sd.base, "_req", MagicMock(side_effect=[{"version": {}}, empty]))
    rows = {row["id"]: row for row in checks.run(["tools_es", "tools_graph"], False, "admin")}
    assert rows["tools_graph"]["status"] == status
    assert rows["tools_es"]["status"] == ("ng" if count else "skipped")
    assert not fake.calls()
