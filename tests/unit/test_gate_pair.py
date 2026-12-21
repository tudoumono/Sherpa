"""計測時に共有環境・不完全な結果を正常として扱わない。"""
import json
from pathlib import Path

import pytest

from scripts.ci import gate_pair, gate_shards


def _bindings():
    return [{"Project": "measure", "Service": name, "Health": "healthy",
             "Publishers": [{"TargetPort": p, "PublishedPort": p + 10000, "URL": "127.0.0.1"} for p in ports]}
            for name, ports in gate_pair._PORTS.items()]


def test_unhealthy_or_default_service_cannot_be_used():
    rows = _bindings()
    assert gate_pair.bindings(rows, "measure")[5432] == 15432
    with pytest.raises(ValueError):
        gate_pair.bindings(rows[:-1], "measure")
    rows[0]["Health"] = "starting"
    with pytest.raises(ValueError):
        gate_pair.bindings(rows, "measure")
    rows[0]["Health"] = "healthy"
    rows[0]["Publishers"][0]["PublishedPort"] = 5432
    with pytest.raises(ValueError):
        gate_pair.bindings(rows, "measure")


def test_shared_ports_rejected_and_shared_dsn_not_inherited(tmp_path, monkeypatch):
    ports = gate_pair.bindings(_bindings(), "measure")
    a = gate_pair.Target(tmp_path, "one", Path("/python"), ports)
    b = gate_pair.Target(tmp_path / "other", "two", Path("/python"), ports)
    with pytest.raises(ValueError):
        gate_pair.revision(a, b)
    monkeypatch.setenv("SHERPA_TEST_PG_DSN", "shared")
    monkeypatch.setenv("DATABASE_URL", "shared")
    env = a.environment(tmp_path)
    assert env["PGPORT"] == "15432" and "SHERPA_TEST_PG_DSN" not in env and "DATABASE_URL" not in env


def test_shard_cannot_mask_missing_or_duplicate_ids(tmp_path):
    def report(label, all_ids, selected):
        data = {"all": all_ids, "selected": selected}
        (tmp_path / f"{label}.json").write_text(json.dumps(data))
        xml = "<testsuites><testsuite>" + "<testcase/>" * len(selected) + "</testsuite></testsuites>"
        (tmp_path / f"{label}.xml").write_text(xml)

    labels = ["a", "b"]
    ids = ["x", "y"]
    report("a", ids, ["x"])
    result = tmp_path / "all.xml"
    for collected, selected in [(ids, ["x"]), (ids, []), (["y"], ["y"])]:
        report("b", collected, selected)
        with pytest.raises(ValueError):
            gate_shards._combine(tmp_path, labels, result)
    report("b", ids, ["y"])
    gate_shards._combine(tmp_path, labels, result)
    assert result.read_text().count("<testcase") == 2


def test_inventory_rejects_lost_result_or_service(tmp_path):
    path = tmp_path / "out.json"
    for states in ([], [["x", "outage"]], [["y", "passed"]], [["x", "passed"], ["x", "passed"]]):
        path.write_text(json.dumps({"status": 0, "collected": ["x"], "results": states}))
        with pytest.raises(ValueError):
            gate_pair.inventory(tmp_path, 1)
    path.write_text(json.dumps({"status": 0, "collected": ["x"], "results": [["x", "passed"]]}))
    assert gate_pair.inventory(tmp_path, 1) == {"x": "passed"}
    with pytest.raises(ValueError):
        gate_pair.inventory(tmp_path, 2)
