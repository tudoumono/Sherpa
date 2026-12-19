"""原本差分をグラフのどの経路にも混ぜない。"""
from sherpa.ingest.world_neo4j import _generation_pred
from sherpa.ingest.world_neo4j_sources import filter_read


def test_neighbors_filter_nodes_and_edges_before_aggregation():
    cypher = (
        f"MATCH (a:Entity) WHERE {_generation_pred('a')} "
        f"MATCH p=(a)-[r:INVOKES*1..2]-(nb:Entity) WHERE {_generation_pred('nb')} "
        f"AND all(n IN nodes(p) WHERE {_generation_pred('n')}) "
        f"AND all(e IN relationships(p) WHERE {_generation_pred('e')}) "
        "WITH nb, head(collect(p)) AS path RETURN path"
    )
    params = {}
    query = filter_read(cypher, params, frozenset({'app/a"1.cbl', 'shared/変更一覧.md'}))
    before = query.split("WITH nb")[0]
    for field in ("a.path", "nb.path", "n.path", "n.membership_paths", "e.doc", "e.binding_paths", "e.sources"):
        assert field in before
    assert params["stale_paths"] == ['app/a"1.cbl', "shared"]
    assert 'app/a"1.cbl' not in query
    assert filter_read(cypher, {}, frozenset()) == cypher


def test_unverifiable_graph_read_stays_closed():
    query = "MATCH (n:Entity) RETURN n.name"
    assert filter_read(query, {}, frozenset({"app/a.cbl"})) is None
    assert filter_read(query, {}, None) is None
    assert filter_read(query + _generation_pred("n"), {}, frozenset({"変更一覧.md"})) is None


def test_unresolved_candidates_and_failure_coverage():
    query = ("MATCH (n:Entity) WHERE n.unresolved_names IS NOT NULL AND "
             f"{_generation_pred('n')} WITH n ORDER BY n.path RETURN collect(n)")
    params = {}
    changed = frozenset({"app/removed.java"})
    before = filter_read(query, params, changed).split("WITH n")[0]
    assert "n.unresolved CONTAINS raw" in before
    assert "$stale_systems" in before
    assert params["stale_systems"] == ["app"] and not params["stale_root"]
    failure = "MATCH (m:SherpaMeta {world_id:$w}) RETURN m.plugin_failures AS pf"
    assert filter_read(failure, {}, changed) == failure
