"""`graph_impact` の小さくした形（辺の表・ほかの経路の辺・関連資料のまとめ・ファイルの先頭の行）と、`graph_neighbors` の言及の欄の単体試験。

Neo4j は使わない（探索の結果 `world_neo4j.world_impact` などだけを固定の結果に差し替える）。ファイルの先頭は v1 フィクスチャを読む。
"""
from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")
from sherpa import graph_impact_view, graph_tools, mcp_context, scope_sel
from sherpa.ingest import world_neo4j as WN
from sherpa.parts.read.kb_tools import graph_run

_SHARED = {"type": "COPIES", "doc": "top/m1.cbl", "line": 3}


def _item(cid, name, trace_cids, edges, path=None):
    return {"name": name, "label": "Module", "category": "x", "status": "active", "analyzer": None, "top_scope": "t",
            "path": path or f"top/{name}.cbl", "trace": [n.upper() for n in trace_cids], "evidence": [],
            "canonical_id": cid, "trace_cids": trace_cids, "trace_paths": ["top/p"] * len(trace_cids), "edges": edges}


class _Drv:
    def session(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def close(self):
        pass


@pytest.fixture
def graph(monkeypatch):
    """起点 c0 ← m1 ← (c1, c2)。m1→c0 の辺は c1・c2 の代表の経路に共通。c2→c1 は代表の経路に無い辺。"""
    state = {"extra": [("c2", "c1", {"type": "INVOKES", "doc": "top/c2.cbl", "line": 9}),
                       ("zz", "c1", {"type": "INVOKES", "doc": "top/zz.cbl", "line": 1})]}

    def impact(session, cids, world, sp, depth, info=None, detail=False, **k):
        info.update({"depth_truncated": False})
        if detail:
            info["structure_edges"] = list(state["extra"])
        return [_item("m1", "m1", ["m1", "c0"], [dict(_SHARED)]),
                _item("c1", "c1", ["c1", "m1", "c0"], [{"type": "INVOKES", "doc": "top/c1.cbl", "line": 5}, dict(_SHARED)]),
                _item("c2", "c2", ["c2", "m1", "c0"], [{"type": "INVOKES", "doc": "top/c2.cbl", "line": 7}, dict(_SHARED)])]

    def related(session, cids, world, sp, **k):
        return [{"canonical_id": "d1", "name": "設計", "path": "docs/設計.md", "via": "mention", "line": n,
                 "target": {"canonical_id": t, "name": t}, "_target_path": "top/x.cbl"} for n, t in ((1, "c1"), (2, "c2"))]

    monkeypatch.setattr(graph_tools, "_open_driver", lambda: _Drv())
    monkeypatch.setattr(WN, "get_world_entities", lambda *a, **k: [{"canonical_id": "c0", "label": "Module", "name": "S",
                                                                    "path": "top/s.cbl"}])
    monkeypatch.setattr(WN, "world_impact", impact)
    monkeypatch.setattr(WN, "world_related_documents", related)
    monkeypatch.setattr(WN, "read_unresolved", lambda *a, **k: {"available": True, "items": [], "omitted": 0})
    monkeypatch.setattr(WN, "read_plugin_failures", lambda *a, **k: [])
    monkeypatch.setattr(WN, "read_unparsed_sources", lambda *a, **k: None)
    monkeypatch.setattr(WN, "read_generation", lambda *a, **k: "gen-1")
    mcp_context.DEFAULT.page_tokens.clear()
    yield state
    mcp_context.DEFAULT.page_tokens.clear()


def _run(args=None, head_of=None, max_bytes=None):
    return graph_tools.run("graph_impact", {"canonical_id": "c0", **(args or {})}, "w", None, max_bytes=max_bytes,
                           head_of=head_of)


def test_a_shared_edge_is_written_once_and_routes_point_into_the_table(graph):
    res = _run()
    edges = res["edges"]
    shared = [i for i, e in enumerate(edges) if (e["from"], e["to"]) == ("m1", "c0")]
    assert len(shared) == 1
    for it in res["impact"]:
        hops = [(edges[i]["from"], edges[i]["to"]) for i in it["route"]]
        assert hops == list(zip(_trace(it), _trace(it)[1:]))
    assert "_edges" not in json.dumps(res, ensure_ascii=False)


def _trace(it):
    return {"m1": ["m1", "c0"], "c1": ["c1", "m1", "c0"], "c2": ["c2", "m1", "c0"]}[it["canonical_id"]]


def test_other_structural_edges_between_returned_nodes_are_in_the_table_and_others_are_not(graph):
    res = _run()
    pairs = {(e["from"], e["to"]) for e in res["edges"]}
    assert ("c2", "c1") in pairs and ("zz", "c1") not in pairs  # ページに無いノードの辺は載せない
    used = {i for it in res["impact"] for i in it["route"]}
    other = [e for i, e in enumerate(res["edges"]) if i not in used]
    assert [(e["from"], e["to"]) for e in other] == [("c2", "c1")]


def test_the_extra_edges_are_capped_and_the_rest_is_counted(graph, monkeypatch):
    graph["extra"] = [("c1", "c2", {"type": "INVOKES", "doc": f"top/x{i}.cbl", "line": i}) for i in range(20)]
    res = _run()
    used = {i for it in res["impact"] for i in it["route"]}
    assert len(res["edges"]) - len(used) == graph_impact_view.EXTRA_EDGES_PER_ITEM * len(res["impact"])
    assert res["edges_omitted"] == 20 - graph_impact_view.EXTRA_EDGES_PER_ITEM * len(res["impact"])


def test_edges_share_a_route_index_only_when_all_evidence_is_equal():
    edge = {**_SHARED, "from": "m1", "to": "c0", "confirm": "conditional", "assumption": ["条件A"],
            "sources": [{"file": "top/spec.md", "line": 2}]}
    variants = [edge, {**edge, "assumption": ["条件B"]}, {**edge, "confirm": "confirmed"},
                {**edge, "sources": [{"file": "top/spec.md", "line": 3}]}, {**edge, "sources_overflow_count": 1},
                {**edge, "rule": "別の規則"}, {**edge, "from": "c0", "to": "m1"}]
    equal = {**dict(reversed(edge.items())), "sources": [{"line": 2, "file": "top/spec.md"}]}
    result = {"impact": [{"_edges": variants}], "flow_candidates": [{"_edges": [equal]}]}
    graph_impact_view.apply_table(result, "c0", [])
    assert result["edges"] == variants
    assert result["impact"][0]["route"] == list(range(len(variants)))
    assert result["flow_candidates"][0]["route"] == [0]


def test_extra_edges_match_structure_but_keep_different_conditions_and_direction():
    edge = {**_SHARED, "from": "m1", "to": "c0", "confirm": "conditional", "assumption": ["条件A"]}
    route = {**edge, "via": "COPY", "sources": [{"file": "top/spec.md"}]}
    reverse = {**edge, "from": "c0", "to": "m1"}
    other = {**edge, "assumption": ["条件B"]}
    result = {"impact": [{"_edges": [route]}]}
    graph_impact_view.apply_table(result, "c0", [edge, reverse, reverse, other, {**edge, "confirm": "confirmed"}])
    assert result["edges"] == [route, reverse, other]
    assert result["edges_omitted"] == 1 and result["impact"][0]["route"] == [0]


def test_related_documents_are_one_row_per_document(graph):
    res = _run()
    assert res["related_documents"] == [{"canonical_id": "d1", "name": "設計", "path": "docs/設計.md", "mentions": [
        {"target": "c1", "target_id": "c1", "via": "mention", "line": 1},
        {"target": "c2", "target_id": "c2", "via": "mention", "line": 2}]}]


def test_the_light_list_has_no_table_and_no_head(graph):
    res = _run({"evidence_limit": 0}, head_of=lambda p: "1行目\n2行目")
    assert "edges" not in res and all("head" not in it and "route" not in it for it in res["impact"])


def test_heads_are_the_first_lines_within_the_limits_and_only_where_readable(graph):
    long = "\n".join(f"{i}行目 " + "あ" * 40 for i in range(10))
    res = _run(head_of=lambda p: None if p == "top/c2.cbl" else long)
    heads = {it["canonical_id"]: it.get("head") for it in res["impact"]}
    assert heads["c2"] is None
    assert heads["c1"].count("\n") <= graph_impact_view.HEAD_LINES - 1
    assert len(heads["c1"].encode("utf-8")) <= graph_impact_view.HEAD_MAX_BYTES and heads["c1"].startswith("0行目")


def test_heads_are_dropped_from_the_tail_before_items_when_the_page_is_small(graph):
    long = "あ" * 200
    full = _run(head_of=lambda p: long)
    size = graph_tools.json_bytes(full)
    budget = int((size - 300) / 0.8)
    res = _run(head_of=lambda p: long, max_bytes=budget)
    assert graph_tools.json_bytes(res) <= graph_tools.page_bytes_for(budget)
    assert len(res["impact"]) == len(full["impact"])  # 影響先より先に先頭の行を削る
    has = [("head" in it) for it in res["impact"]]
    assert has == sorted(has, reverse=True) and not all(has)


def test_the_head_reader_uses_the_file_head_guards():
    head_of = graph_run._head_reader("v1", scope_sel.ALL, None)
    assert head_of("4期/03_開発/01_ソース/BILLGEN.cbl").lstrip().startswith("IDENTIFICATION DIVISION.")
    assert graph_run._head_reader("v1", ["4期/01_標準"], None)("4期/03_開発/01_ソース/BILLGEN.cbl") is None
    assert head_of("4期/03_開発/01_ソース/無い.cbl") is None and head_of("../outside.cbl") is None


def test_the_head_reader_skips_excluded_files(monkeypatch):
    from sherpa import path_rules
    monkeypatch.setenv(path_rules.ENV_KEY, json.dumps({"v1": [{"path": "4期/03_開発", "kind": "exclude"}]}))
    assert graph_run._head_reader("v1", scope_sel.ALL, None)("4期/03_開発/01_ソース/BILLGEN.cbl") is None


def test_graph_neighbors_puts_mentions_apart_from_structural_edges(monkeypatch):
    from sherpa import lens_service
    from sherpa import mcp_server as M
    card = {"name": "BILLGEN", "label": "Module", "category": "プログラム", "role": "実装", "distance": 1, "path": [],
            "evidence": {"grep": [], "edges": [{"type": "INVOKES", "from": "BILLGEN", "to": "TAXCALC"},
                                               {"type": "DOCUMENTS", "from": "設計", "to": "BILLGEN", "line": 4}]}}
    monkeypatch.setattr(lens_service, "neighbor_cards", lambda world, term, sp=None, **kw: [dict(card)])
    monkeypatch.setenv("SHERPA_MCP_WORLD", "v1")
    resp = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "graph_neighbors", "arguments": {"name": "BILLGEN"}}})
    view = json.loads(resp["result"]["content"][0]["text"])["neighbors"][0]
    assert [e["type"] for e in view["edges"]] == ["INVOKES"]
    assert view["mentions"] == [{"type": "DOCUMENTS", "from": "設計", "to": "BILLGEN", "line": 4}]
