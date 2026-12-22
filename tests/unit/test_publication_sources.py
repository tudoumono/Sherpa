"""検索データが古い場合は、現在の原本だけを参照する。"""
from __future__ import annotations

import pytest

from sherpa import grep_tool, path_rules, worlds
from sherpa.es import search
from sherpa.ingest import resolve_settings, source_scan
from sherpa.providers.codex import sandbox
from sherpa.publication import binding, manifest, sources

WORLD = "test"


@pytest.fixture
def original(monkeypatch, tmp_path):
    monkeypatch.setenv("SHERPA_USE_FIXTURES", "0")
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setenv(path_rules.ENV_KEY, "{}")
    root = tmp_path / "original"
    root.mkdir()
    path = root / "sample.txt"
    path.write_text("before")
    with worlds.pin_world_root(WORLD, root), resolve_settings.pinned(WORLD, settings={}):
        sig, _, access = manifest.scan(WORLD)
        record = dict(slot="A", id="one", sig=sig, access=access, status="ready")
        for folder in sources.derived_roots(WORLD):
            folder.mkdir(parents=True, exist_ok=True)
        with binding.select(WORLD, record):
            yield path, record


@pytest.mark.parametrize("change", ["replace", "delete", "rules", "missing"])
def test_changed_original_keeps_direct_reads_only(original, change):
    path, record = original
    if change == "replace":
        path.write_text("after!")
    elif change == "delete":
        path.unlink()
    elif change == "rules":
        record["access"] = "different"
    else:
        record.pop("sig")
    with sources.checking(WORLD):
        assert not sources.available(WORLD)
        assert sandbox._direct_read_roots(WORLD) == [str(path.parent.resolve())]
        roots, _, _ = grep_tool._prepare_roots(WORLD, None, ocr=True)
        assert roots == [(path.parent, False)]
        assert search.search(WORLD, "before", scope_paths=["demo"]) == ([], "es_unavailable")
        assert search.search_knn_only(WORLD, "before", scope_paths=["demo"]) == ([], "es_unavailable")
        assert search.search_exact(WORLD, ["before"], scope_paths=["demo"]) == ([], "es_unavailable")
    assert sources.available(WORLD)


@pytest.mark.parametrize("name,args,field", [
    ("graph_resolve", {"name": "Sample"}, "candidates"),
    ("graph_impact", {"canonical_id": "sample"}, "impact"),
    ("graph_neighbors", {"name": "Sample"}, "neighbors"),
    ("graph_neighbors", {"name": "Sample", "offset": 2}, "neighbors"),
])
@pytest.mark.parametrize("root_change", [False, True, "scoped"])
def test_unverifiable_graph_is_not_a_complete_empty_result(original, monkeypatch, name, args, field, root_change):
    import json
    from unittest.mock import MagicMock

    from neo4j import GraphDatabase
    from sherpa import mcp_server
    from sherpa.publication import state

    path, record = original
    if root_change:
        if root_change == "scoped":
            path = path.parent / "system" / "変更一覧.md"
            path.parent.mkdir()
            args = {**args, "path_prefix": "system/sub"}
        else:
            path = path.with_name("変更一覧.md")
        path.write_text("before")
    record["sig"], files, _ = manifest.scan(WORLD)
    path.write_text("replacement")
    connection = MagicMock()
    connection.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = {"files": files}
    monkeypatch.setattr(state, "_connect", connection)
    driver = MagicMock()
    session = driver.return_value.session.return_value.__enter__.return_value
    session.run.return_value.data.return_value = []
    monkeypatch.setattr(GraphDatabase, "driver", driver)
    monkeypatch.setenv("SHERPA_MCP_WORLD", WORLD)
    monkeypatch.setenv("SHERPA_MCP_SCOPE_ALL", "1")
    with sources.checking(WORLD):
        if root_change == "scoped":
            assert sources.excluded(WORLD) == {"system/変更一覧.md"}
        else:
            assert sources.excluded(WORLD) == ({path.name} if root_change else None)
        response = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": name, "arguments": args}})
    body = json.loads(response["result"]["content"][0]["text"])
    assert body.get("error_code") == "graph_unavailable", body
    assert body[field] == [] and body.get("count") is None
    assert body["coverage"]["complete"] is False
    assert {"kind": "graph_unavailable"} in body["coverage"]["limits"]


def test_same_answer_shares_the_observation_but_next_answer_rescans(original, monkeypatch):
    path, _ = original
    calls = []
    signature = source_scan._scan_walk

    def observe(world):
        calls.append(WORLD)
        return signature(world)

    monkeypatch.setattr(source_scan, "_scan_walk", observe)
    with sources.checking(WORLD):
        assert sources.available(WORLD)
        assert len(sandbox._direct_read_roots(WORLD)) == 4
        with sources.checking(WORLD):
            assert sources.available(WORLD)
        assert calls == [WORLD]
    path.unlink()
    with sources.checking(WORLD):
        assert not sources.available(WORLD)
    assert calls == [WORLD, WORLD]


def test_private_registry_cannot_collect_public_indices(monkeypatch):
    from sherpa import reconcile
    from sherpa.es import base, indices
    from sherpa.publication import binding

    live = base._index("sample")
    with binding.select("sample", {"slot": "B"}):
        candidate = base._index("sample")
        assert live != candidate
        monkeypatch.setattr(indices, "list_kb_indices", lambda: [live, candidate])
        assert indices.orphan_indices(["sample"]) == []
        assert reconcile.reconcile_derivatives() == {"skipped": "private_registry"}


@pytest.mark.parametrize("mutation", ["replace", "delete", "exchange"])
def test_only_changed_original_is_excluded(original, monkeypatch, mutation):
    from sherpa.publication import state

    path, record = original
    stable = path.with_name("stable.txt")
    stable.write_text("unchanged")
    record["sig"], files, _ = manifest.scan(WORLD)
    monkeypatch.setattr(state, "files", lambda *_: files)
    if mutation == "replace":
        path.write_text("after!")
    else:
        path.unlink()
        if mutation == "exchange":
            path.with_name("new.txt").write_text("before")
    with sources.checking(WORLD):
        assert sources.excluded(WORLD) == {path.name}
        assert not sources.available(WORLD)
        assert sandbox._direct_read_roots(WORLD) == [str(path.parent.resolve())]
    files[stable.name][2] += 1
    with sources.checking(WORLD):
        assert sources.excluded(WORLD) is None


@pytest.mark.parametrize("value,expected", [(None, "記録がありません"), ("different", "除外設定")])
def test_inspection_explains_unavailable_original(original, value, expected):
    _, record = original
    record["access"] = value
    with sources.checking(WORLD):
        assert sources.excluded(WORLD) is None
        assert expected in sources.unavailable_reason(WORLD)


def test_timestamp_only_change_requires_matching_content(original, monkeypatch):
    import os

    from sherpa.publication import state

    path, record = original
    record["sig"], files, _ = manifest.scan(WORLD)
    monkeypatch.setattr(state, "files", lambda *_: files)
    os.utime(path, (100, 100))
    with sources.checking(WORLD):
        assert sources.available(WORLD)
    path.write_text("after!")
    os.utime(path, (100, 100))
    with sources.checking(WORLD):
        assert not sources.available(WORLD)
    path.write_text("before")
    with sources.checking(WORLD):
        assert sources.available(WORLD)
