"""旧公開記録のない資料から直接構築したグラフだけの照合。"""
from __future__ import annotations

from . import binding, manifest


def _connect():
    from neo4j import GraphDatabase
    from sherpa.ingest import world_neo4j

    env = world_neo4j._env()
    return GraphDatabase.driver(env["uri"], auth=(env["user"], env["pw"]), connection_timeout=3,
                                connection_acquisition_timeout=3, max_transaction_retry_time=0)


def generation(world, connect=_connect):
    from neo4j import Query

    with connect() as driver:
        with driver.session() as session:
            row = session.run(Query("MATCH (m:SherpaMeta {world_id:$w}) "
                                    "WHERE m.active_generation=m.generation RETURN m.generation AS g", timeout=3),
                              w=binding.storage(world)).single()
            return row["g"] if row else None


def matches(world, slot, connect=_connect):
    from sherpa.ingest import source_scan

    stamp = slot.get("graph_source")
    if not stamp or slot.get("status") != "ready" or stamp.get("id") != slot.get("id"):
        return False
    snapshot = source_scan.world_state(world)
    sig, files = snapshot
    return bool(sig and files and sig == stamp["sig"] and snapshot.scan.walk.complete
                and all(None not in values for values in files.values())
                and manifest.reading_conditions(world, snapshot.scan.walk.root) == stamp["access"]
                and stamp["generation"] and generation(world, connect) == stamp["generation"])
