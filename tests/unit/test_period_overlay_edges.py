"""期の重ね合わせの辺（`ingest.graph.overlay_edges`）: 辺ごとの見え方（`views`）と、見え方ごとにたどった影響先。"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path

import pytest

from sherpa.ingest import periods
from sherpa.ingest.graph import build as gbuild
from sherpa.ingest.graph import overlay, overlay_edges
from sherpa.ingest.graph.periods_select import PeriodSelect

ROOT = Path(__file__).resolve().parents[2]
OV = ROOT / "fixtures" / "period-overlay"
W = "w"
K = "販売管理/基幹/"
J = "販売管理/バッチ/"
IMPACT_TYPES = ("INVOKES", "COPIES", "CONTAINS", "ACCESSES", "BUILT_FROM")


def _cid(label: str, rel: str, name: str) -> str:
    return f"{label}:{W}:{rel}#{name}"


A24 = _cid("module", K + "2024年度/src/PGMA.cbl", "PGMA")
A26 = _cid("module", K + "2026年度/src/PGMA.cbl", "PGMA")
B24 = _cid("module", K + "2024年度/src/PGMB.cbl", "PGMB")
B25 = _cid("module", K + "2025年度/src/PGMB.cbl", "PGMB")
C24 = _cid("module", K + "2024年度/src/PGMC.cbl", "PGMC")
C26 = _cid("module", K + "2026年度/src/PGMC.cbl", "PGMC")
D25 = _cid("module", K + "2025年度/src/PGMD.cbl", "PGMD")
E24 = _cid("module", K + "2024年度/src/PGME.cbl", "PGME")
CPYX = _cid("copybook", K + "2024年度/copy/CPYX.cpy", "CPYX")
CPYZ = _cid("copybook", "販売管理/共通/copy/CPYZ.cpy", "CPYZ")
JOBA = _cid("batch", K + "2024年度/jcl/JOBA.jcl", "JOBA")
JOBB = _cid("batch", J + "2024年度/jcl/JOBB.jcl", "JOBB")
JOBC = _cid("batch", J + "2025年度/jcl/JOBC.jcl", "JOBC")
F24 = _cid("module", K + "2024年度/src/PGMF.cbl", "PGMF")
G24 = _cid("module", K + "2024年度/src/PGMG.cbl", "PGMG")
JOBD24 = K + "2024年度/jcl/JOBD.jcl"
JOBD26 = K + "2026年度/jcl/JOBD.jcl"
SUM = f"dataset:{W}:販売管理#SALES.SUM"
OLD = f"dataset:{W}:販売管理#SALES.OLD"
AOUT = f"dataset:{W}:販売管理#SALES.AOUT"


def _temp(jcl: str) -> str:
    return f"dataset:{W}:販売管理#{jcl}:&&WORK"


@pytest.fixture(scope="module")
def graph():
    files = sorted((p, p.relative_to(OV).as_posix()) for p in OV.rglob("*") if p.is_file())
    nodes, edges, flags = gbuild.build_world(str(OV), W, files=files)
    return {n["cid"]: n for n in nodes}, edges, flags


def _edges(graph) -> dict:
    out = {}
    for e in graph[1]:
        key = (e["src"], e["dst"])
        assert key not in out or out[key]["type"] != e["type"], f"同じ辺が 2 本ある: {key}"
        out[key] = e
    return out


def _views(graph, src, dst):
    return _edges(graph)[(src, dst)].get("views")


def _impact(graph, start: str, view: str) -> set:
    """見え方 view の辺だけを逆向きにたどった影響先（`views` の無い辺はどちらの見え方でも通る）。"""
    into = defaultdict(set)
    for e in graph[1]:
        if e["type"] in IMPACT_TYPES and (e.get("views") is None or view in e["views"]):
            into[e["dst"]].add(e["src"])
    seen, todo = {start}, [start]
    while todo:
        for m in into.get(todo.pop(), ()):
            if m not in seen:
                seen.add(m)
                todo.append(m)
    return seen - {start}


def _reach(graph, start: str, view: str) -> set:
    out = defaultdict(set)
    for e in graph[1]:
        if e["type"] in IMPACT_TYPES and (e.get("views") is None or view in e["views"]):
            out[e["src"]].add(e["dst"])
    seen, todo = {start}, [start]
    while todo:
        for m in out.get(todo.pop(), ()):
            if m not in seen:
                seen.add(m)
                todo.append(m)
    return seen - {start}


def test_period_edges_and_latest_edges_are_told_apart(graph):
    assert _views(graph, B25, A24) == ["period"]
    assert _views(graph, B25, A26) == ["latest"]
    assert _views(graph, JOBA, A24) == ["period"]
    assert _views(graph, JOBA, A26) == ["latest"]
    assert _views(graph, JOBA, B24) == ["period"]
    assert _views(graph, JOBA, B25) == ["latest"]
    assert _views(graph, JOBB, A24) == ["period"]
    assert _views(graph, JOBB, A26) == ["latest"]
    assert _views(graph, JOBC, D25) == ["period", "latest"]


def test_superseded_sources_are_period_only(graph):
    for e in graph[1]:
        if e["src"] in (A24, B24):
            assert e["views"] == ["period"], e


def test_edges_between_latest_versions_hold_in_both_views(graph):
    assert _views(graph, D25, B25) == ["period", "latest"]
    assert _views(graph, D25, CPYZ) == ["period", "latest"]
    assert _views(graph, A26, CPYX) == ["period", "latest"]
    assert _views(graph, A26, C26) == ["period", "latest"]


def test_added_edges_carry_latest_view_assumption(graph):
    added = [e for e in graph[1] if e.get("views") == ["latest"]]
    assert {(e["src"], e["dst"]) for e in added} == {(B25, A26), (JOBA, A26), (JOBA, B25), (JOBB, A26), (A26, AOUT)}
    for e in added:
        assert e["assumption"] == [overlay_edges.ASSUME_LATEST]
        assert e["confirm"] == "confirmed"
        assert e["doc"] == graph[0][e["src"]]["path"]
        assert all(s["doc_id"] == s["file"] and s["doc_id"] in (e["doc"], *(e.get("binding_paths") or ())) for s in e["sources"])


def test_versioned_common_parts_are_not_relinked_to_latest(graph):
    assert not [e for e in graph[1] if e["src"] == A26 and "共通部品" in e["dst"]]


def test_edges_outside_periods_and_mentions_have_no_views(graph):
    for e in graph[1]:
        if e["type"] == "DOCUMENTS" or e["src"].split(":", 2)[2].startswith("会計/"):
            assert "views" not in e, e
    assert not [f for f in graph[2] if f.get("reason") in (overlay_edges.DROPPED_REASON, overlay_edges.SKIPPED_REASON)]


def test_latest_impact_reaches_only_latest_versions(graph):
    assert _impact(graph, A26, "latest") == {JOBA, JOBB, B25, D25, JOBC}
    assert B25 not in _impact(graph, E24, "latest")
    assert B24 not in _impact(graph, E24, "latest")
    assert _impact(graph, E24, "period") == {B24, JOBA}


def test_common_copybook_outside_periods_reaches_only_latest_users(graph):
    assert _views(graph, B24, CPYZ) == ["period"]
    assert _impact(graph, CPYZ, "latest") == {D25, JOBC}
    assert B24 in _impact(graph, CPYZ, "period")


def test_period_view_from_old_version_does_not_reach_latest(graph):
    assert A26 not in _impact(graph, A24, "period")
    assert A26 not in _reach(graph, A24, "period")
    assert A26 not in _reach(graph, JOBA, "period")
    assert C24 in _reach(graph, A24, "period")


def test_latest_impact_counts_each_program_once(graph):
    nodes = graph[0]
    rels = sorted(p.relative_to(OV).as_posix() for p in OV.rglob("*") if p.is_file())
    ps = PeriodSelect(periods.read_periods(rels, lambda r: (OV / r).read_text(encoding="utf-8")))
    for start in (A26, CPYX, C26, D25):
        hits = [nodes[c]["path"] for c in _impact(graph, start, "latest") if nodes[c].get("path")]
        logical = [overlay.logical_of(ps, p)[0] if ps.period_of(p) else p for p in hits]
        assert len(logical) == len(set(logical)), (start, hits)


def _with_config(copy_paths=(), path_aliases=None):
    """fixtures/period-overlay の期と対応表を読んだ作業領域に解決の設定を置き、論理パスへ写した設定を返す。"""
    files = sorted((p, p.relative_to(OV).as_posix()) for p in OV.rglob("*") if p.is_file())
    b = gbuild._start(str(OV), W, files, {"copy_paths": list(copy_paths), "path_aliases": path_aliases or {}})
    gbuild._read_periods(b)
    overlay.apply(b)
    return overlay_edges._logical_config(b, b.period_select, b.effective_map)


def test_resolve_settings_are_mapped_to_logical_paths():
    cfg = _with_config(copy_paths=[K + "2024年度/copy", "会計/src", "販売管理/共通/copy"],
                       path_aliases={"inc": K + "2025年度/src", "acct": "会計/src"})
    assert cfg["copy_paths"] == [K + "copy", "会計/src", "販売管理/共通/copy"]
    assert cfg["path_aliases"] == {"inc": K + "src", "acct": "会計/src"}


def test_build_marks_are_judged_on_each_original_path():
    old, new = K + "2024年度/src/Makefile", K + "2026年度/src/Makefile"
    pairs = [(new, K + "src/Makefile"), ("会計/src/Makefile", "会計/src/Makefile")]
    # 旧版だけに付いた印・旧い期のフォルダの印は、最新版（2026年度）の判定に当たらない
    for marks in ({old: "skip"}, {K + "2024年度": "skip"}, {K + "2024年度/src": "skip", new: "read"}):
        assert overlay_edges.logical_marks(marks, pairs) == {K + "src/Makefile": "read", "会計/src/Makefile": "read"}
    assert overlay_edges.logical_marks({K + "2026年度": "skip"}, pairs)[K + "src/Makefile"] == "skip"
    assert overlay_edges.logical_marks({"会計/src": "skip"}, pairs)["会計/src/Makefile"] == "skip"
    assert overlay_edges.logical_marks(None, [(K + "2026年度/src/PGMA.cbl", K + "src/PGMA.cbl")]) == {K + "src/PGMA.cbl": "skip"}


def test_shared_dataset_flows_follow_the_latest_job(graph):
    assert graph[0][SUM]["membership_paths"] == [JOBD24, JOBD26]
    assert _views(graph, F24, SUM) == ["period", "latest"]
    assert _views(graph, SUM, G24) == ["period", "latest"]
    assert _views(graph, F24, OLD) == ["period"]          # 置き換わった JCL だけが結んでいた


def test_temporary_dataset_of_latest_job_is_mapped_back(graph):
    assert _views(graph, F24, _temp(JOBD26)) == ["period", "latest"]
    assert _views(graph, _temp(JOBD26), G24) == ["period", "latest"]
    assert _views(graph, F24, _temp(JOBD24)) == ["period"]
    assert _views(graph, _temp(JOBD24), G24) == ["period"]


def test_node_only_in_the_latest_build_is_registered_with_original_paths(graph):
    nodes, _all, flags = graph
    node = nodes[AOUT]
    assert node["path"] == K + "2024年度/jcl/JOBA.jcl" and node["membership_paths"] == [K + "2024年度/jcl/JOBA.jcl"]
    assert node["category"] == "2024年度" and "latest" not in node
    assert all(x["doc_id"] == K + "2024年度/jcl/JOBA.jcl" for x in node["sources"])
    e = _edges(graph)[(A26, AOUT)]
    assert e["views"] == ["latest"] and e["binding_paths"] == [K + "2024年度/jcl/JOBA.jcl"]
    assert not [f for f in flags if f.get("reason") == overlay_edges.DROPPED_REASON]


def _ctx():
    files = sorted((p, p.relative_to(OV).as_posix()) for p in OV.rglob("*") if p.is_file())
    b = gbuild._start(str(OV), W, files, None)
    gbuild._read_periods(b)
    overlay.apply(b)
    return b.period_select, b.effective_map


def test_views_of_multi_file_nodes_ignore_the_representative_path():
    ps, emap = _ctx()
    mod = {"path": K + "2026年度/src/PGMA.cbl", "latest": True}
    shared = {"path": "販売管理/共通部品/v1.0/copy/CPYV.cpy", "latest": False,   # 代表のパスが並べられない置き場・置き換わった版
              "membership_paths": ["販売管理/共通部品/v1.0/copy/CPYV.cpy", K + "2026年度/src/PGMA.cbl"]}
    key = ("FLOWS_TO", "a", "d")
    kw = {"ps": ps, "emap": emap}
    assert overlay_edges.edge_views(key, mod, shared, None, over={}, **kw) == ["period"]
    assert overlay_edges.edge_views(key, mod, shared, None, over={key: 1}, **kw) == ["period", "latest"]
    assert overlay_edges.edge_views(key, shared, mod, None, over={key: 1}, **kw) == ["period", "latest"]
    outside = {"path": "会計/src/PGMA.cbl"}
    assert overlay_edges.edge_views(key, shared, outside, None, over={}, **kw) is None
    assert overlay_edges.edge_views(key, shared, outside, [JOBD26], over={}, **kw) == ["period"]


def test_incomplete_latest_build_blocks_publishing(monkeypatch):
    real = overlay_edges._structure

    def cut(*a, **k):
        o = real(*a, **k)
        o.flags.append({"doc": K + "src/PGMA.cbl", "reason": "changed_between_passes", "action": "blocked"})
        return o
    monkeypatch.setattr(overlay_edges, "_structure", cut)
    files = sorted((p, p.relative_to(OV).as_posix()) for p in OV.rglob("*") if p.is_file())
    _nodes, edges, flags = gbuild.build_world(str(OV), W, files=files)
    assert not [e for e in edges if "views" in e]
    assert AOUT not in {e["dst"] for e in edges}
    blocked = [f for f in flags if f.get("action") == "blocked"]
    assert blocked == [{"reason": overlay_edges.INCOMPLETE_REASON, "action": "blocked", "doc": K + "2026年度/src/PGMA.cbl", "count": 1}]


def test_flow_to_a_place_that_cannot_be_compared_is_not_added(graph):
    """2026年度の JCL が版を並べた共通部品の COBOL を呼び DD を持つとき、2 回目にだけできるデータセットへの流れは足さず、ノードも残さない。"""
    nodes, edges, _flags = graph
    vout = f"dataset:{W}:販売管理#SALES.VOUT"
    assert vout not in nodes
    assert not [e for e in edges if vout in (e["src"], e["dst"])]
    pgmv = _cid("module", "販売管理/共通部品/v2.0/src/PGMV.cbl", "PGMV")
    assert not [e for e in edges if e["dst"] == pgmv and e.get("views") == ["latest"]]
