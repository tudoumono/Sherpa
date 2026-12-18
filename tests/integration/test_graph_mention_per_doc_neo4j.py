"""文書単位の言及の差し替え（`graph_doc_mentions.reflect`・1 トランザクション）が、本物の Neo4j の上で全体の組み直しと同じグラフになることの結合試験（要 Neo4j）。

資料フォルダと書き換えは単体の性質の試験（tests/unit/test_graph_mention_per_doc.py）と同じ仕込み。書き換えの前の全体を読み込んで控えを保存し、
文書単位で差し替えたもの（資料フォルダ A）と、書き換えの後の全体を読み込んだもの（B）の、公開中の世代のノードと線の属性（保存用の印を除く）とメタの件数を比べる。
"""
from __future__ import annotations

import random
import sys
import uuid
from pathlib import Path

import pytest
from tests._replace_row import offline_row

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))
from test_graph_mention_per_doc import W, _text, _write_rag, world  # noqa: E402,F401

from sherpa import worlds  # noqa: E402
from sherpa.ingest import graph_doc_mentions, world_graph, world_neo4j  # noqa: E402

pytestmark = pytest.mark.integration


def _driver():
    from neo4j import GraphDatabase
    env = world_neo4j._env()
    return GraphDatabase.driver(env["uri"], auth=(env["user"], env["pw"]))


def _retarget(graph: tuple, world: str) -> tuple:
    nodes, edges, _flags = graph
    swap = lambda v: v.replace(f":{W}:", f":{world}:")  # noqa: E731
    return ([{**n, "cid": swap(n["cid"]), "world_id": world} for n in nodes],
            [{**e, "src": swap(e["src"]), "dst": swap(e["dst"])} for e in edges])


def _dump(drv, world: str) -> tuple:
    """公開中の世代のノードと線の属性（保存用の印と資料フォルダの名前を除く）と、メタの件数。"""
    with drv.session() as s:
        nodes = s.run("MATCH (m:SherpaMeta {world_id:$w}) MATCH (n:Entity {world_id:$w, graph_generation:m.active_generation}) "
                      "RETURN labels(n) AS labels, properties(n) AS props", w=world).data()
        edges = s.run("MATCH (m:SherpaMeta {world_id:$w}) "
                      "MATCH (a:Entity {world_id:$w, graph_generation:m.active_generation})-[r]->(b:Entity {world_id:$w}) "
                      "WHERE r.graph_generation=m.active_generation "
                      "RETURN a.canonical_id AS a, type(r) AS type, b.canonical_id AS b, properties(r) AS props", w=world).data()
        meta = s.run("MATCH (m:SherpaMeta {world_id:$w}) RETURN m.node_count AS nc, m.edge_count AS ec", w=world).single()

    def norm(v):
        if isinstance(v, str):
            return v.replace(f":{world}:", ":w:").replace(world, "w")
        if isinstance(v, list):
            return [norm(x) for x in v]
        if isinstance(v, dict):
            return {k: norm(x) for k, x in v.items() if k not in ("storage_id", "graph_generation")}
        return v
    n = sorted(({"labels": sorted(r["labels"]), "props": norm(r["props"])} for r in nodes), key=lambda r: r["props"]["canonical_id"])
    e = sorted((norm(r) for r in edges), key=lambda r: (r["a"], r["type"], r["b"]))
    return n, e, (meta["nc"], meta["ec"]), (len(nodes), len(edges))


@pytest.fixture
def graphs(world, monkeypatch):  # noqa: F811
    src, entries = world
    other = f"mention_per_doc_full_{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(worlds, "world_dir", lambda w: src if w == W else None)
    drv = _driver()
    yield src, entries, other, drv
    with drv.session() as s:
        for w in (W, other):
            s.run("MATCH (n:Entity {world_id:$w}) DETACH DELETE n", w=w)
            s.run("MATCH (m:SherpaMeta {world_id:$w}) DELETE m", w=w)
    drv.close()


def _load(world: str, nodes, edges, on_written=None):
    env = world_neo4j._env()
    return world_neo4j.load_world(nodes, edges, world, env["uri"], env["user"], env["pw"], row=offline_row(world),
                                  **({"on_written": on_written} if on_written else {}))


@pytest.mark.parametrize("seed", range(3))
def test_swap_on_neo4j_equals_loading_the_whole_rebuild(graphs, seed):
    src, entries, other, drv = graphs
    rng = random.Random(seed)
    for rel in entries:
        _write_rag(rel, _text(rng, rng.choice(["none", "some", "all"])))
    with world_graph.mention_capture() as box:
        before = world_graph.build_world(src, W)
    _load(W, before[0], before[1], on_written=graph_doc_mentions.saver(W, box[0]))
    changed = sorted(rng.sample(sorted(entries), rng.randint(1, len(entries))))
    for rel in changed:
        _write_rag(rel, _text(rng, rng.choice(["none", "some", "all"])))
    after = world_graph.build_world(src, W)
    _load(other, *_retarget(after, other))

    counts = graph_doc_mentions.reflect(W, [(rel, entries[rel][0]) for rel in changed], row=offline_row(W))

    got, want = _dump(drv, W), _dump(drv, other)
    assert got[0] == want[0] and got[1] == want[1]
    assert got[2] == got[3] == want[3] == counts
    env = world_neo4j._env()
    assert world_neo4j.check_graph_counts(W, env["uri"], env["user"], env["pw"]) is None


def test_swap_is_rolled_back_when_a_mentioned_node_is_missing(graphs):
    """言及の先のノードが公開中の世代に無ければ、1 トランザクションごと取り消され、グラフは前のまま。"""
    src, entries, _other, drv = graphs
    rng = random.Random(0)
    for rel in entries:
        _write_rag(rel, _text(rng, "some"))
    with world_graph.mention_capture() as box:
        before = world_graph.build_world(src, W)
    gone = {n["cid"] for n in before[0] if n["path"] == "注文管理/本番資料/app/Money.java"}
    _load(W, [n for n in before[0] if n["cid"] not in gone],
          [e for e in before[1] if e["src"] not in gone and e["dst"] not in gone],
          on_written=graph_doc_mentions.saver(W, box[0]))
    snapshot = _dump(drv, W)
    _write_rag("注文管理/本番資料/仕様.xlsx", "Money を使う。\n")

    with pytest.raises(graph_doc_mentions.IndexUnusable):
        graph_doc_mentions.reflect(W, [("注文管理/本番資料/仕様.xlsx", entries["注文管理/本番資料/仕様.xlsx"][0])], row=offline_row(W))

    assert _dump(drv, W) == snapshot
