"""差分保存の資料フォルダに変更一覧の削除の行を足して実 Neo4j に取り込み、削除した版が最新の見え方から外れ、過去の見え方と印が保たれることを確かめる（要 Neo4j・`make up`）。"""
from __future__ import annotations

import pathlib
import shutil

import pytest
from _world_registry import register_test_world

from sherpa import period_compare, scope_sel, tool_dispatch
from sherpa.ingest import periods, world_graph, world_neo4j
from sherpa.ingest.graph import PeriodSelect
from sherpa.ingest.period_text import read_text_via
from sherpa.ingest.world_neo4j_view import DELETED_START_NOTE
from tests._replace_row import offline_row

ROOT = pathlib.Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures" / "period-overlay"
WORLD = "period_overlay_deleted_test"      # 使い捨て（テスト後に削除）
K = "販売管理/基幹"


def _cid(label: str, path: str, name: str) -> str:
    return f"{label}:{WORLD}:{path}#{name}"


A24 = _cid("module", f"{K}/2024年度/src/PGMA.cbl", "PGMA")
A26 = _cid("module", f"{K}/2026年度/src/PGMA.cbl", "PGMA")
B24 = _cid("module", f"{K}/2024年度/src/PGMB.cbl", "PGMB")
B25 = _cid("module", f"{K}/2025年度/src/PGMB.cbl", "PGMB")
JOBA = _cid("batch", f"{K}/2024年度/jcl/JOBA.jcl", "JOBA")


def _ledger_of(root: pathlib.Path):
    """取り込みの台帳の代わりに、資料フォルダの木から比べの道具の材料を作る（削除の行を書いた変更一覧を引くため）。"""
    rels = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
    read = read_text_via(lambda rel: root / rel)
    ps = PeriodSelect(periods.read_periods(rels, read))
    return period_compare.Loaded(ps, tuple(rels), deleted=period_compare.deleted_rows(ps, read))


@pytest.fixture(scope="module")
def loaded(tmp_path_factory):
    from neo4j import GraphDatabase
    root = tmp_path_factory.mktemp("kb") / "kb"
    shutil.copytree(FIXTURE, root)
    lst = root / K / "2026年度" / "変更一覧.csv"
    lst.write_text(lst.read_text(encoding="utf-8") + "削除,src/PGMB.cbl\n", encoding="utf-8")
    ledger, real_load = _ledger_of(root), period_compare.load
    mp = pytest.MonkeyPatch()
    mp.setattr(period_compare, "load", lambda world: ledger if world == WORLD else real_load(world))
    nodes, edges, _flags = world_graph.build_world(root, WORLD)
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
        mp.undo()


def _run(name, args):
    return tool_dispatch.run_tool(name, args, WORLD, scope_sel.ALL)[0]


def test_deleted_version_is_stored_with_its_mark_and_resolved_as_deleted(loaded):
    with loaded.session() as s:
        rec = s.run("MATCH (n:Entity {world_id:$w, canonical_id:$c}) RETURN n.latest AS l, n.latest_basis AS b", w=WORLD, c=B25).single()
    assert (rec["l"], rec["b"]) == (False, "deleted")
    flags = {c["canonical_id"]: (c.get("deleted"), c.get("superseded")) for c in _run("graph_resolve", {"name": "PGMB"})["candidates"]}
    assert flags[B25] == (True, None) and flags[B24] == (None, True)


def test_latest_impact_no_longer_reaches_the_deleted_version(loaded):
    res = _run("graph_impact", {"canonical_id": A26})
    assert res["view"] == "latest"
    got = {i["canonical_id"] for i in res["impact"]}
    assert B25 not in got and B24 not in got


def test_impact_from_the_deleted_version_keeps_its_period_relations_with_a_note(loaded):
    res = _run("graph_impact", {"canonical_id": B25})
    assert res["view"] == "period" and res.get("view_note") == DELETED_START_NOTE
    old = _run("graph_impact", {"canonical_id": A24})
    assert old["view"] == "period" and {B24, B25, JOBA} <= {i["canonical_id"] for i in old["impact"]}
