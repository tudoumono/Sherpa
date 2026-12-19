"""グラフの保存世代の書き込み・切り替えと削除（`load_world`・`write_world`・`switch_world`・`delete_world` が使う）。"""
from __future__ import annotations

from ..publication.binding import storage

import json
import uuid
from dataclasses import dataclass, field

from ..store import replace_rows
from ..store.replace_rows import ReplaceRow
from . import world_neo4j


@dataclass
class GraphDraft:
    """非公開の保存世代へ書き終え、まだ切り替えていないグラフ（`_switch_draft` が公開する）。"""
    world_id: str
    generation: str
    previous: str | None                 # 書いた時点で公開中だった世代
    expected_nodes: int
    expected_edges: int
    loaded: tuple[int, int]              # 返す `(ノード, 辺)`
    plugin_failures: list = field(default_factory=list)
    unparsed_sources: dict = field(default_factory=dict)
    build_report: dict = field(default_factory=dict)


def _write_draft(s, nodes, edges, world_id: str, plugin_failures, unparsed_sources, build_report, step) -> GraphDraft:
    """① schema を流す ② 前回の作りかけの世代を消してから、新しい世代を小分けに書く（公開しない）。"""
    nodes_by_label: dict[str, list] = {}
    for n in nodes:
        nodes_by_label.setdefault(n["label"], []).append(n)
    edges_by_type: dict[str, list] = {}
    for e in edges:
        edges_by_type.setdefault(e["type"], []).append(e)
    generation = uuid.uuid4().hex[:16]
    for c in world_neo4j.WORLD_CONSTRAINTS:
        s.run(c)
    active = s.run("MATCH (m:SherpaMeta {world_id:$w}) RETURN m.active_generation AS g", w=storage(world_id)).single()
    _delete_inactive_generations(s, world_id, keep_generation=active["g"] if active else None)
    _write_generation(s, world_id, generation, nodes_by_label, edges_by_type, step)
    return GraphDraft(world_id, generation, active["g"] if active and active["g"] else None,
                      len({n["cid"] for n in nodes}), len({(e["src"], e["type"], e["dst"]) for e in edges}),
                      (len(nodes), len(edges)), list(plugin_failures or []), dict(unparsed_sources or {}),
                      dict(build_report or {}))


def _switch_draft(s, draft: GraphDraft, row: ReplaceRow, *, tidy: bool = True) -> tuple[int, int]:
    """③ 実物件数を確かめてメタの公開中の世代を 1 tx で切り替える ④ 古い世代を小分けに消す（`tidy` が偽なら ④ は後片付けの `_drop_old` に残す）。
    切替の前に `row` へ古い世代の名前と「入れ替えた」を書き、古い世代を消し終えたら「古いものを消した」にする。
    """
    world_id, generation = draft.world_id, draft.generation
    replace_rows.before_swap(row, world_id, "graph", old=[draft.previous] if draft.previous else [])

    def _switch(tx):
        node_count = tx.run(
            "MATCH (n:Entity {world_id:$w, graph_generation:$gen}) RETURN count(n) AS c",
            w=storage(world_id), gen=generation,
        ).single()["c"]
        edge_count = tx.run(
            "MATCH (:Entity {world_id:$w, graph_generation:$gen})-[r]->() "
            "WHERE r.graph_generation=$gen RETURN count(r) AS c",
            w=storage(world_id), gen=generation,
        ).single()["c"]
        if node_count != draft.expected_nodes or edge_count != draft.expected_edges:
            raise RuntimeError(
                f"graph generation incomplete: nodes={node_count}/{draft.expected_nodes} "
                f"edges={edge_count}/{draft.expected_edges}")
        tx.run(
            "MERGE (m:SherpaMeta {world_id:$w}) "
            "SET m.schema_era=$era, m.node_count=$nc, m.edge_count=$ec, m.unresolved_stored=true, "
            "m.plugin_failures=$pf, m.unparsed_sources=$us, "
            "m.generation=$gen, m.active_generation=$gen, "
            "m.build_report=$br, m.build_marks_sig=$bms, m.ingest_no=$no, m.settings_sig=$ssig",
            br=json.dumps(draft.build_report, ensure_ascii=False),
            bms=draft.build_report.get("applied_sig") or "",
            w=storage(world_id), era=world_neo4j.GRAPH_SCHEMA_ERA, nc=node_count, ec=edge_count, gen=generation,
            no=row.ingest_no, ssig=replace_rows.settings_sig(row, "graph"),
            pf=json.dumps(draft.plugin_failures, ensure_ascii=False),
            us=json.dumps(draft.unparsed_sources, ensure_ascii=False))
        return draft.loaded
    result = world_neo4j._write_world(s, _switch)
    if tidy:
        _delete_inactive_generations(s, world_id, keep_generation=generation)
        replace_rows.after_old_removed(row, world_id, "graph")
    return result


def _drop_old(s, world_id: str, row: ReplaceRow) -> None:
    """公開中でない世代を小分けに消し、`graph` を「古いものを消した」にする。"""
    active = s.run("MATCH (m:SherpaMeta {world_id:$w}) RETURN m.active_generation AS g", w=storage(world_id)).single()
    _delete_inactive_generations(s, world_id, keep_generation=active["g"] if active else None)
    replace_rows.after_old_removed(row, world_id, "graph")


def _delete_inactive_generations(session, world_id: str, *, keep_generation: str | None) -> int:
    """`keep_generation` 以外の保存世代を小分けに削除する。None は旧形式を残して作りかけだけ消す。"""
    deleted = 0
    while True:
        def _apply(tx):
            return tx.run(
                "MATCH (n:Entity {world_id:$w}) "
                "WHERE ($keep IS NULL AND n.graph_generation IS NOT NULL) "
                "   OR ($keep IS NOT NULL AND (n.graph_generation IS NULL OR n.graph_generation<>$keep)) "
                "WITH n LIMIT $lim DETACH DELETE n RETURN count(n) AS c",
                w=storage(world_id), keep=keep_generation, lim=world_neo4j._NEO4J_BATCH_ROWS,
            ).single()["c"]
        count = world_neo4j._write_world(session, _apply)
        deleted += count
        if count < world_neo4j._NEO4J_BATCH_ROWS:
            return deleted


def node_cypher_for(label: str) -> str:
    """ラベル `label` のノードの行（`world_neo4j._node_row`）を `$rows` で受けて、保存世代へ書く Cypher（`$world` を使う）。"""
    return (
        "UNWIND $rows AS row "
        "MERGE (x:Entity {storage_id: row.storage_id}) "
        f"SET x:`{label}`, x.canonical_id=row.cid, x.name=row.name, x.world_id=$world, "
        "x.graph_generation=row.generation, "
        "x.top_scope=row.top, x.phase=row.phase, x.category=row.cat, x.path=row.path, "
        "x.scope_path=row.sp, x.value=row.value, x.membership_paths=row.membership_paths, "
        "x.status=row.status, x.analyzer=row.analyzer, x.sources=row.sources, "
        "x.sources_overflow_count=row.sources_overflow, x.jcl_kind=row.jcl_kind, "
        "x.schema=row.schema, x.qualified_name=row.qualified_name, "
        "x.unresolved=row.unresolved, x.unresolved_names=row.unresolved_names, "
        "x.unresolved_overflow_count=row.unresolved_overflow, x.period=row.period, x.period_place=row.period_place, "
        "x.latest=row.latest, x.latest_basis=row.latest_basis"
    )


def edge_cypher_for(etype: str) -> str:
    """型 `etype` の辺の行（`world_neo4j._edge_row`）を `$rows` で受けて、同じ保存世代の両端の間に書く Cypher（`$world` を使う）。"""
    return (
        "UNWIND $rows AS row "
        "MATCH (a:Entity {world_id:$world, graph_generation:row.generation, canonical_id:row.src}), "
        "      (b:Entity {world_id:$world, graph_generation:row.generation, canonical_id:row.dst}) "
        f"MERGE (a)-[r:`{etype}`]->(b) "
        "SET r.world_id=$world, r.graph_generation=row.generation, r.doc=row.doc, r.line=row.line, "
        "r.status=row.status, r.sources=row.sources, r.sources_overflow_count=row.sources_overflow, "
        "r.via=row.via, r.binding_paths=row.binding_paths, r.confirm=row.confirm, r.assumption=row.assumption, r.views=row.views"
    )


def _write_generation(s, world_id: str, generation: str, nodes_by_label: dict, edges_by_type: dict, step) -> None:
    """新しい世代のノードと辺を `_NEO4J_BATCH_ROWS` 件ずつ別 tx で書く（まだ公開しない）。"""
    loaded = 0
    for label, items in nodes_by_label.items():
        node_cypher = node_cypher_for(label)
        for batch in world_neo4j._batched(items, world_neo4j._NEO4J_BATCH_ROWS):
            rows = [world_neo4j._node_row(n, generation, world_id) for n in batch]
            world_neo4j._write_world(s, lambda tx, q=node_cypher, r=rows: tx.run(q, rows=r, world=storage(world_id)))
            loaded += len(batch)
            step.tick(loaded)
    for etype, items in edges_by_type.items():
        edge_cypher = edge_cypher_for(etype)
        for batch in world_neo4j._batched(items, world_neo4j._NEO4J_BATCH_ROWS):
            rows = [world_neo4j._edge_row(e, generation) for e in batch]
            world_neo4j._write_world(s, lambda tx, q=edge_cypher, r=rows: tx.run(q, rows=r, world=storage(world_id)))
            loaded += len(batch)
            step.tick(loaded)


def _delete_world_entities(session, world_id: str) -> int:
    """資料フォルダの全保存世代を小分けに削除する。"""
    deleted = 0
    while True:
        def _apply(tx):
            return tx.run(
                "MATCH (n:Entity {world_id:$w}) WITH n LIMIT $lim "
                "DETACH DELETE n RETURN count(n) AS c",
                w=storage(world_id), lim=world_neo4j._NEO4J_BATCH_ROWS,
            ).single()["c"]
        count = world_neo4j._write_world(session, _apply)
        deleted += count
        if count < world_neo4j._NEO4J_BATCH_ROWS:
            return deleted


def read_swap_state(world_id: str) -> dict | None:
    """公開中のグラフのメタ `{ingest_no, settings_sig, node_count, edge_count}`（メタが無ければ None）。Neo4j に届かなければ例外にする。"""
    from neo4j import GraphDatabase
    env = world_neo4j._env()
    driver = GraphDatabase.driver(env["uri"], auth=(env["user"], env["pw"]))
    try:
        with driver.session() as s:
            rec = s.run("MATCH (m:SherpaMeta {world_id:$w}) RETURN m.ingest_no AS no, m.settings_sig AS sig, "
                        "m.node_count AS nc, m.edge_count AS ec", w=storage(world_id)).single()
    finally:
        driver.close()
    return None if rec is None else {"ingest_no": int(rec["no"] or 0), "settings_sig": rec["sig"],
                                      "node_count": rec["nc"], "edge_count": rec["ec"]}


def drop_inactive(world_id: str) -> None:
    """公開中でない保存世代（前に止まった入れ替えの旧世代・作りかけ）を消す。公開中の世代には触れない。"""
    from neo4j import GraphDatabase
    env = world_neo4j._env()
    driver = GraphDatabase.driver(env["uri"], auth=(env["user"], env["pw"]))
    try:
        with driver.session() as s:
            active = s.run("MATCH (m:SherpaMeta {world_id:$w}) RETURN m.active_generation AS g", w=storage(world_id)).single()
            _delete_inactive_generations(s, world_id, keep_generation=active["g"] if active else None)
    finally:
        driver.close()
