"""辺の根拠の集約（`ingest/graph/aggregate.py`）の単体テスト。

集約の結果（代表・根拠の並び・重複除き・注入による宣言型の畳み込み・超過件数）が、全候補の根拠を作って並べる素直なやり方
（`cap_sources`）と同じであること、集約の後に候補の一覧を手放すことを確かめる。
"""
from __future__ import annotations

import random

from sherpa.ingest.analyzers import registry as analyzer_registry
from sherpa.ingest.graph import aggregate
from sherpa.ingest.graph.state import WorldBuild

_VIAS = ["inject", "field_type", "call", "import", "extends", None, "", "zzz_unknown"]


def _reference(raw: list) -> list:
    groups: dict = {}
    for e in raw:
        groups.setdefault((e["src"], e["type"], e["dst"]), []).append(e)
    out = []
    for cands in groups.values():
        rep = cands[0]
        for e in cands[1:]:
            if analyzer_registry.via_priority_rank(e.get("via")) < analyzer_registry.via_priority_rank(rep.get("via")):
                rep = e
        sources, overflow = aggregate.cap_sources([aggregate._edge_source(e) for e in cands], first=aggregate._edge_source(rep))
        edge = {k: v for k, v in rep.items() if not k.startswith("_")}
        edge["sources"] = sources
        edge.update(aggregate.merge_confirm(cands))
        if any(e.get("_binding_path") for e in cands):
            edge["binding_paths"] = sorted({e["_binding_path"] for e in cands if e.get("_binding_path")})
        if overflow:
            edge["sources_overflow_count"] = overflow
        out.append(edge)
    return out


def _candidates(seed: int) -> list:
    rnd = random.Random(seed)
    out = []
    for _ in range(rnd.randint(1, 400)):
        e = {"src": rnd.choice("abc"), "type": rnd.choice(["INVOKES", "COPIES"]), "dst": rnd.choice("xy"),
             "doc": rnd.choice(["p/a.java", "p/b.java", "q/c.java"]), "line": rnd.randint(1, 30)}
        via = rnd.choice(_VIAS)
        if via is not None:
            e["via"] = via
        if rnd.random() < 0.7:
            e["_rule"] = rnd.choice(["nearest_name", "single_import", ""])
        if rnd.random() < 0.5:
            e["_from_def"] = rnd.choice([None, {}, {"file": "p/a.java", "key": "M"}, {"file": "p/b.java", "key": None}])
        if rnd.random() < 0.3:
            e["_evidence_text"] = rnd.choice(["呼び出し", "宣言", ""])
        if rnd.random() < 0.2:
            e["_confirm"] = rnd.choice(["confirmed", "conditional"])
            e["_assumption"] = [rnd.choice(["期A", "期B"])]
        if rnd.random() < 0.1:
            e["_binding_path"] = rnd.choice(["b1", "b2"])
        if rnd.random() < 0.2:
            e["include_path"] = rnd.choice(["inc/a.h", "inc/b.h"])
        out.append(e)
    return out


def test_aggregate_matches_sorting_every_candidate_source():
    for seed in range(300):
        raw = _candidates(seed)
        expected = _reference([dict(e) for e in raw])
        assert aggregate.aggregate_pass2_edges([dict(e) for e in raw]) == expected, seed


def test_many_candidates_on_one_edge_keep_the_first_20_and_count_the_rest():
    raw = [{"src": "a", "type": "INVOKES", "dst": "b", "doc": "x.cbl", "line": i, "via": "call"} for i in range(5000, 0, -1)]
    [edge] = aggregate.aggregate_pass2_edges(raw)
    assert [s["line"] for s in edge["sources"]] == [5000, *range(1, 20)]
    assert edge["sources_overflow_count"] == 4980 and edge["line"] == 5000


def test_finalize_releases_the_candidates_after_aggregation():
    b = WorldBuild(world_dir=".", world_id="w", files=[], copy_paths=[], path_aliases={}, name_rules=[])
    b.link_edges = [{"src": "a", "type": "INVOKES", "dst": "b", "doc": "x.cbl", "line": i, "via": "call"} for i in range(50)]
    aggregate.finalize(b)
    assert len(b.edges) == 1 and b.link_edges == []
