"""公開中の検索データの診断は、未確認と空を区別する。"""
import io
from unittest.mock import MagicMock
from urllib.error import HTTPError

import pytest

from sherpa import mcp_context, search_diagnostics as sd
from sherpa.publication import binding


@pytest.fixture(autouse=True)
def public_slot():
    with binding.select("sample", {"slot": "B"}), mcp_context.use(mcp_context.McpContext({"SHERPA_MCP_WORLD": "sample"})):
        yield


def es(monkeypatch, reply):
    def request(method, path, body=None, **kw):
        assert kw["timeout"] <= 3
        if path == "/":
            return {"version": {"number": "8.0"}}
        assert path == "/" + sd.base.physical_index("publication:B:sample") + "/_search"
        assert body["size"] == 0 and body["track_total_hits"] == 1
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(sd.base, "_req", request)
    return sd.inspect_storage("elasticsearch", "sample")["stages"]


@pytest.mark.parametrize("count,failed,status", [(1, 0, "ok"), (0, 0, "ng"), (0, 1, "incomplete")])
def test_index_data(monkeypatch, count, failed, status):
    stages = es(monkeypatch, {"hits": {"total": {"value": count}}, "timed_out": False, "_shards": {"failed": failed}})
    assert [s["status"] for s in stages[:3]] == ["ok", "ok", status]
    if status == "ok":
        assert stages[-1]["status"] == "incomplete"
    assert ("空です" in stages[-1]["detail"]) == (not count and not failed)


@pytest.mark.parametrize("detail,status", [(b'{"error":{"type":"index_not_found_exception"}}', "ng"),
                                           (b"not found", "incomplete")])
def test_only_explicit_missing_index_is_absence(monkeypatch, detail, status):
    stages = es(monkeypatch, HTTPError("private", 404, "private", {}, io.BytesIO(detail)))
    assert stages[-1]["status"] == status and "private" not in str(stages)


@pytest.mark.parametrize("exc,expected", [(HTTPError("private", 403, "private", {}, None), ["ok", "ng"]),
                                          (ConnectionRefusedError("private"), ["ng", "incomplete"])])
def test_connection_and_auth(monkeypatch, exc, expected):
    monkeypatch.setattr(sd.base, "_req", MagicMock(side_effect=exc))
    stages = sd.inspect_storage("elasticsearch", "sample")["stages"]
    assert [s["status"] for s in stages] == [*expected, "incomplete"]
    assert "private" not in str(stages)


@pytest.mark.parametrize("meta,status", [(None, "ng"), ({"era":"old"}, "ng"), ({"era":sd.graph.GRAPH_SCHEMA_ERA}, "ok")])
@pytest.mark.parametrize("other", [None, {"exists": 1}])
def test_graph_generation_and_seed(monkeypatch, meta, status, other):
    import neo4j

    driver = MagicMock()
    monkeypatch.setattr(neo4j.GraphDatabase, "driver", driver)
    run = driver.return_value.__enter__.return_value.session.return_value.__enter__.return_value.run
    run.return_value.single.side_effect = [meta, other if meta is None else {"name": "private-name", "cid": "test-id"}]
    result = sd.inspect_storage("neo4j", "sample")
    assert result["stages"][2 if meta is None else 3]["status"] == status
    assert "private-name" not in str(result["stages"])
    assert result["seed"] == (("private-name", "test-id") if status == "ok" else None)
    if meta is None:
        assert ("別世代" in result["stages"][2]["detail"]) == bool(other)
    assert "active_generation" in str(run.call_args_list[0].args[0])
    for call in run.call_args_list:
        assert call.kwargs["w"] == "publication:B:sample"
        assert call.args[0].timeout <= 3


def test_missing_records_probe_only_index_without_fetching_documents(monkeypatch):
    calls = []

    def request(method, path, body=None, **kwargs):
        if path == "/":
            return {"version": {"number": "8.0"}}
        assert method == "POST" and path.endswith("/_search")
        calls.append(body)
        return {"hits": {"total": {"value": 1}}, "timed_out": False, "_shards": {"failed": 0}}

    monkeypatch.setattr(sd.base, "_req", request)
    result = sd.inspect_storage("elasticsearch", "sample")
    assert result["source_unavailable"] and not result["seed"]
    assert [b["size"] for b in calls] == [0, 0]
    assert calls[1]["query"]["bool"]["must"] == [{"match": {"text": "確認"}}]
    assert [s["status"] for s in result["stages"][-2:]] == ["ok", "incomplete"]


@pytest.mark.parametrize("saved, indexed, status", [(None, None, "incomplete"), ("a", "b", "incomplete"), ("a", "a", "ok")])
def test_absent_manifest_compares_restored_records_without_permitting_recheck(monkeypatch, saved, indexed, status):
    from sherpa import store
    from sherpa.publication import recheck_diagnostics

    monkeypatch.setattr(sd.state, "files", lambda *args: None)
    monkeypatch.setattr(store, "get_world_status_row", lambda *a, **kw: {"last_sig": saved})
    monkeypatch.setattr(sd.indices, "_index_meta_read", lambda world: ({"content_sig": indexed}, False))
    stages = []
    assert recheck_diagnostics.inspect("sample", {"live": {}}, stages) is None
    by_label = {s["label"]: s["status"] for s in stages}
    assert by_label["索引の識別情報"] == status
    assert by_label["原本ごとのハッシュ"] == by_label["再照合の可否"] == "incomplete"
