"""差分保存の資料フォルダ（fixtures/period-overlay）を実 Neo4j に取り込み、最新の見え方と期の時点の見え方で影響・近傍・起点の候補が分かれることを確かめる（要 Neo4j・`make up`）。"""
from __future__ import annotations

import pathlib
import re

import pytest
from _world_registry import register_test_world

from sherpa import impact_service, lens_service, scope_sel, tool_dispatch
from sherpa.ingest import world_graph, world_neo4j
from tests._replace_row import offline_row

ROOT = pathlib.Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures" / "period-overlay"
WORLD = "period_overlay_test"      # 使い捨て（テスト後に削除）
K = "販売管理/基幹"
J = "販売管理/バッチ"


def _cid(label: str, path: str, name: str) -> str:
    return f"{label}:{WORLD}:{path}#{name}"


A24 = _cid("module", f"{K}/2024年度/src/PGMA.cbl", "PGMA")
A26 = _cid("module", f"{K}/2026年度/src/PGMA.cbl", "PGMA")
B24 = _cid("module", f"{K}/2024年度/src/PGMB.cbl", "PGMB")
B25 = _cid("module", f"{K}/2025年度/src/PGMB.cbl", "PGMB")
D25 = _cid("module", f"{K}/2025年度/src/PGMD.cbl", "PGMD")
E24 = _cid("module", f"{K}/2024年度/src/PGME.cbl", "PGME")
JOBA = _cid("batch", f"{K}/2024年度/jcl/JOBA.jcl", "JOBA")
JOBB = _cid("batch", f"{J}/2024年度/jcl/JOBB.jcl", "JOBB")
JOBC = _cid("batch", f"{J}/2025年度/jcl/JOBC.jcl", "JOBC")
LATEST_OF_A26 = {JOBA, JOBB, B25, D25, JOBC}
F24 = _cid("module", f"{K}/2024年度/src/PGMF.cbl", "PGMF")
G24 = _cid("module", f"{K}/2024年度/src/PGMG.cbl", "PGMG")
SUM = f"dataset:{WORLD}:販売管理#SALES.SUM"
OLD = f"dataset:{WORLD}:販売管理#SALES.OLD"
AOUT = f"dataset:{WORLD}:販売管理#SALES.AOUT"
TEMP26 = f"dataset:{WORLD}:販売管理#{K}/2026年度/jcl/JOBD.jcl:&&WORK"


@pytest.fixture(scope="module")
def loaded():
    from neo4j import GraphDatabase
    nodes, edges, _flags = world_graph.build_world(FIXTURE, WORLD)
    env = world_neo4j._env()
    world_neo4j.load_world(nodes, edges, WORLD, env["uri"], env["user"], env["pw"], row=offline_row(WORLD))
    register_test_world(WORLD)
    drv = GraphDatabase.driver(env["uri"], auth=(env["user"], env["pw"]))
    try:
        yield drv
    finally:
        with drv.session() as s:
            s.run("MATCH (n) WHERE n.world_id=$w AND (n:Entity OR n:SherpaMeta) DETACH DELETE n", w=WORLD)
        drv.close()


def _run(name, args):
    return tool_dispatch.run_tool(name, args, WORLD, scope_sel.ALL)[0]


def _impact(cid, **args):
    return _run("graph_impact", {"canonical_id": cid, **args})


def _views_of(drv, rows) -> list:
    """辺の表の行（from・to・type）ごとの保存された `views`。行の from・to はたどった順で、保存の向きとは限らない（書き込みの `FLOWS_TO` など）。"""
    out = []
    with drv.session() as s:
        for r in rows:
            recs = list(s.run("MATCH (a:Entity {world_id:$w, canonical_id:$f})-[e]-(b:Entity {world_id:$w, canonical_id:$t}) "
                              "WHERE type(e)=$ty RETURN e.views AS v", w=WORLD, f=r["from"], t=r["to"], ty=r["type"]))
            out.extend([x["v"] for x in recs] or ["missing"])
    return out


def test_latest_view_reaches_only_latest_versions(loaded):
    res = _impact(A26)
    assert res["view"] == "latest"
    got = {i["canonical_id"] for i in res["impact"]}
    assert got == LATEST_OF_A26
    assert A24 not in got and B24 not in got
    inherited = {i["canonical_id"] for i in res["impact"] if i.get("inherited")}
    assert inherited == {JOBA, JOBB, B25, D25}


def test_latest_route_has_no_period_only_edges(loaded):
    res = _impact(A26)
    views = _views_of(loaded, res["edges"])
    assert "missing" not in views
    assert all(v is None or "latest" in v for v in views), views


def test_period_view_from_old_version_does_not_reach_latest(loaded):
    res = _impact(A24)
    assert res["view"] == "period"
    got = {i["canonical_id"] for i in res["impact"]}
    assert A26 not in got
    assert {B24, B25, JOBA, JOBB} <= got
    assert all(v is None or "period" in v for v in _views_of(loaded, res["edges"]))


def test_old_only_call_is_not_in_latest_impact(loaded):
    res = _impact(E24)
    assert res["view"] == "latest"
    assert not [i for i in res["impact"] if i["name"] == "PGMB"]


def test_latest_impact_counts_each_program_once(loaded):
    for cid in (A26, _cid("copybook", f"{K}/2024年度/copy/CPYX.cpy", "CPYX"), D25):
        paths = [i["path"] for i in _impact(cid)["impact"]]
        logical = [re.sub(r"/20\d\d年度/", "/", p) for p in paths]
        assert len(logical) == len(set(logical)), paths


def test_name_start_drops_superseded_versions(loaded):
    with loaded.session() as s:
        out = impact_service.run_impact(s, "PGMA", WORLD, scope_sel.ALL)
    assert out["view"] == "latest"
    assert out["superseded_starts"] == 1
    assert A24 not in {x["canonical_id"] for x in out["starts"]}
    paths = {i["path"] for i in out["items"]}
    assert f"{K}/2024年度/src/PGMB.cbl" not in paths
    assert f"{K}/2025年度/src/PGMB.cbl" in paths
    assert "会計/src/PGMQ.cbl" in paths      # 期を持たない別のシステムの同名は今までどおりたどる


def test_resolve_puts_latest_version_first(loaded):
    res = _run("graph_resolve", {"name": "PGMA"})
    order = [c["canonical_id"] for c in res["candidates"]]
    assert order.index(A26) < order.index(A24)
    flags = {c["canonical_id"]: c.get("superseded") for c in res["candidates"]}
    assert flags[A24] is True and flags[A26] is None
    assert flags[_cid("module", "会計/src/PGMA.cbl", "PGMA")] is None


def test_neighbors_from_latest_version_skip_superseded(loaded):
    with loaded.session() as s:
        got = {n["cid"] for n in lens_service.neo4j_related(s, [A26], WORLD, scope_sel.ALL)}
    assert B25 in got
    assert A24 not in got and B24 not in got


def test_unmarked_start_in_marked_world_uses_latest_view(loaded):
    res = _impact(_cid("module", "会計/src/PGMA.cbl", "PGMA"))
    assert res["view"] == "latest"
    assert {i["name"] for i in res["impact"]} == {"PGMQ"}      # 期を持たない別のシステムの辺は見え方で絞らない


def test_common_copybook_outside_periods_reaches_only_latest_users(loaded):
    res = _impact(_cid("copybook", "販売管理/共通/copy/CPYZ.cpy", "CPYZ"))
    assert res["view"] == "latest"
    assert {i["canonical_id"] for i in res["impact"]} == {D25, JOBC}      # 旧版だけが使っていた B(2024) は出ない


def _edge_views(drv, src, dst):
    with drv.session() as s:
        rec = s.run("MATCH (a:Entity {world_id:$w, canonical_id:$f})-[e:FLOWS_TO]->(b:Entity {world_id:$w, canonical_id:$t}) "
                    "RETURN e.views AS v", w=WORLD, f=src, t=dst).single()
    return rec["v"] if rec else "missing"


def test_neighbors_of_mixed_name_anchors_follow_only_the_latest_version(loaded):
    info: dict = {}
    with loaded.session() as s:
        got = {n["cid"] for n in lens_service.neo4j_related(s, [A24, A26], WORLD, scope_sel.ALL, view_info=info)}
    assert info == {"view": "latest", "superseded_starts": 1}
    assert B25 in got
    assert B24 not in got and A24 not in got


def test_shared_and_temporary_datasets_keep_the_latest_flows(loaded):
    assert _edge_views(loaded, F24, SUM) == ["period", "latest"]
    assert _edge_views(loaded, SUM, G24) == ["period", "latest"]
    assert _edge_views(loaded, F24, TEMP26) == ["period", "latest"]
    assert _edge_views(loaded, F24, OLD) == ["period"]
    res = _impact(F24, flow_depth=2)
    flow = {i["canonical_id"] for i in res.get("flow_candidates") or []}
    assert {SUM, TEMP26, G24} <= flow
    assert OLD not in flow


def test_dataset_only_in_the_latest_build_is_stored_and_reached(loaded):
    with loaded.session() as s:
        rec = s.run("MATCH (n:Entity {world_id:$w, canonical_id:$c}) RETURN n.path AS p, n.membership_paths AS m",
                    w=WORLD, c=AOUT).single()
    assert rec is not None and rec["p"] == f"{K}/2024年度/jcl/JOBA.jcl"
    assert _edge_views(loaded, A26, AOUT) == ["latest"]
    res = _impact(A26, flow_depth=1)
    assert AOUT in {i["canonical_id"] for i in res.get("flow_candidates") or []}
