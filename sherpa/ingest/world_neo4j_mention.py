"""公開中のグラフの保存世代の中で、文書の言及の線と Document ノードだけを 1 トランザクションで差し替える。
設計: docs/design/rag.md「グラフの言及の文書単位の差し替え」
"""
from __future__ import annotations

from ..publication.binding import storage

import uuid

from ..store import replace_rows
from ..store.replace_rows import ReplaceRow
from . import world_neo4j, world_neo4j_write
from .graph import document_cid, mention_max_per_doc


class MentionGraphStale(RuntimeError):
    """公開中の世代・保存形式が控えと違う、または言及の先のノードが公開中の世代に無い（何も書いていない）。"""


def read_active(world: str) -> str | None:
    """公開中のグラフの保存世代（`:SherpaMeta.active_generation`）。メタが無い・保存形式が今のコードと違えば None。Neo4j に届かなければ例外のまま伝える。"""
    from neo4j import GraphDatabase
    env = world_neo4j._env()
    driver = GraphDatabase.driver(env["uri"], auth=(env["user"], env["pw"]))
    try:
        with driver.session() as s:
            rec = s.run("MATCH (m:SherpaMeta {world_id:$w}) RETURN m.active_generation AS g, m.schema_era AS era",
                        w=storage(world)).single()
    finally:
        driver.close()
    if rec is None or rec["era"] != world_neo4j.GRAPH_SCHEMA_ERA:
        return None
    return rec["g"] or None


def swap_doc_mentions(world: str, generation: str, rels: list, nodes: list, edges: list, *, row: ReplaceRow) -> tuple[int, int]:
    """文書 `rels` の言及を、公開中の保存世代 `generation` の中で差し替え、メタの `(ノード数, 線の数)` を返す。
    ① 項目 `graph` に「入れ替えた」を先に書く ② 文書を小分け（`chunks`）にし、1 回ずつ別のトランザクションで: 公開中の世代と保存形式を確かめる →
    その文書からの言及の線を消す → 要る Document ノードと新しい線を同じ世代に書く（先のノードが無ければ取り消す）→ 線の無くなった Document を消す →
    メタの件数（増減）・世代の印・行の番号と設定の値を直す ③ 「古いものを消した」にする。
    守ること: 公開中でない世代には書かない。1 文書の差し替えは 1 つのトランザクションの中で済ませる。取り消したときは `MentionGraphStale`
    （その回の分は前のまま。先に済んだ回の文書は新しい）。
    """
    from neo4j import GraphDatabase
    world_neo4j._check_vocab(nodes, edges)
    env = world_neo4j._env()
    driver = GraphDatabase.driver(env["uri"], auth=(env["user"], env["pw"]))
    try:
        with driver.session() as s:
            replace_rows.before_swap(row, world, "graph")
            counts = None
            for part_rels, part_nodes, part_edges in chunks(rels, nodes, edges):
                cids = sorted({document_cid(world, rel) for rel in part_rels})
                counts = world_neo4j._write_world(
                    s, lambda tx, c=cids, n=part_nodes, e=part_edges: _swap(tx, world, generation, c, n, e, row))
            replace_rows.after_old_removed(row, world, "graph")
            return counts
    finally:
        driver.close()


def chunks(rels: list, nodes: list, edges: list) -> list:
    """文書を、1 回のトランザクションで触る行の見込み（新しいノードと線 ＋ 消す線の上限 `mention_max_per_doc`）が `_NEO4J_BATCH_ROWS` を超えないように分ける。
    1 文書は分けない（上限を超える 1 文書は 1 回で書く）。戻りは `[(rels, nodes, edges)]`（文書の並びはそのまま）。"""
    limit = world_neo4j._NEO4J_BATCH_ROWS
    by_doc: dict = {rel: ([], []) for rel in rels}
    for n in nodes:
        by_doc[n["path"]][0].append(n)
    for e in edges:
        by_doc[e["doc"]][1].append(e)
    out: list = []
    cur: tuple = ([], [], [])
    size = 0
    for rel in rels:
        doc_nodes, doc_edges = by_doc[rel]
        cost = len(doc_nodes) + len(doc_edges) + mention_max_per_doc()
        if cur[0] and size + cost > limit:
            out.append(cur)
            cur, size = ([], [], []), 0
        cur[0].append(rel)
        cur[1].extend(doc_nodes)
        cur[2].extend(doc_edges)
        size += cost
    if cur[0]:
        out.append(cur)
    return out


def _swap(tx, world: str, generation: str, cids: list, nodes: list, edges: list, row: ReplaceRow) -> tuple[int, int]:
    """`swap_doc_mentions` の②（1 トランザクションの中身）。"""
    meta = tx.run("MATCH (m:SherpaMeta {world_id:$w}) RETURN m.active_generation AS g, m.schema_era AS era, "
                  "m.node_count AS nc, m.edge_count AS ec", w=storage(world)).single()
    if (meta is None or meta["g"] != generation or meta["era"] != world_neo4j.GRAPH_SCHEMA_ERA
            or meta["nc"] is None or meta["ec"] is None):
        raise MentionGraphStale(f"公開中のグラフの世代が控えと違います: world={world}")
    p = {"w": storage(world), "g": generation, "cids": cids}
    docs_q = "MATCH (d:Entity {world_id:$w, graph_generation:$g}) WHERE d.canonical_id IN $cids "
    before = tx.run(docs_q + "RETURN count(d) AS c", **p).single()["c"]
    dropped = tx.run("MATCH (d:Entity {world_id:$w, graph_generation:$g})-[r:DOCUMENTS]->() "
                     "WHERE d.canonical_id IN $cids AND r.via='mention' DELETE r RETURN count(r) AS c", **p).single()["c"]
    if nodes:
        tx.run(world_neo4j_write.node_cypher_for("Document"), world=storage(world),
               rows=[world_neo4j._node_row(n, generation, world) for n in nodes])
    made = 0
    if edges:
        made = tx.run(world_neo4j_write.edge_cypher_for("DOCUMENTS") + " RETURN count(r) AS c", world=storage(world),
                      rows=[world_neo4j._edge_row(e, generation) for e in edges]).single()["c"]
    if made != len(edges):
        raise MentionGraphStale(f"言及の先のノードが公開中の世代にありません: world={world} 書けた線={made}/{len(edges)}")
    tx.run(docs_q + "AND d:Document AND NOT (d)-[:DOCUMENTS]->() DETACH DELETE d", **p)
    after = tx.run(docs_q + "RETURN count(d) AS c", **p).single()["c"]
    nc, ec = meta["nc"] + after - before, meta["ec"] - dropped + made
    tx.run("MATCH (m:SherpaMeta {world_id:$w}) SET m.node_count=$nc, m.edge_count=$ec, m.generation=$rev, "
           "m.ingest_no=$no, m.settings_sig=$ssig",
           w=storage(world), nc=nc, ec=ec, rev=f"{generation}.{uuid.uuid4().hex[:8]}",
           no=row.ingest_no, ssig=replace_rows.settings_sig(row, "graph"))
    return nc, ec
