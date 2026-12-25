"""確認専用の資料フォルダで、既知の呼び出し元を MCP からたどる。"""
from __future__ import annotations

import re
import uuid

from . import graph_connection
from .connectivity_base import _Ng

_CREATE = """
CREATE (:SherpaMeta {world_id:$world, schema_era:$era, mcp_check:$key, active_generation:$key}),
       (source:Entity:Module {world_id:$world, graph_generation:$key, mcp_check:$key,
           canonical_id:$caller, name:'Caller', path:'sample/Caller.java'}),
       (target:Entity:Module {world_id:$world, graph_generation:$key, mcp_check:$key,
           canonical_id:$callee, name:'Callee', path:'sample/Callee.java'}),
       (source)-[:INVOKES {graph_generation:$key, via:'call', doc:'sample/Caller.java'}]->(target)
"""
_DELETE = """
MATCH (n:Entity {world_id:$world, mcp_check:$key}) DETACH DELETE n
WITH count(*) AS removed
MATCH (m:SherpaMeta {world_id:$world, mcp_check:$key}) DELETE m
"""


def _verify(session, callee, caller):
    result = session.call("graph_impact", {"canonical_id": callee, "depth": 1, "flow_depth": 0,
                                           "evidence_limit": 0})
    body = result.body if isinstance(result.body, dict) else {}
    if (not result.ok or body.get("error_code") or body.get("deadline_exceeded")
            or (body.get("transfer") or {}).get("has_more")
            or body.get("truncated") or (body.get("coverage") or {}).get("limits")):
        raise _Ng("確認用グラフの影響範囲を最後まで探索できませんでした。")
    start, items = body.get("start"), body.get("impact")
    if not isinstance(start, dict) or start.get("canonical_id") != callee:
        raise _Ng("確認用グラフの起点を取得できませんでした。")
    item = items[0] if isinstance(items, list) and len(items) == 1 else None
    if (not isinstance(item, dict) or item.get("canonical_id") != caller or item.get("via") != ["INVOKES"]
            or type(item.get("distance")) is not int or item["distance"] != 1):
        raise _Ng("確認用グラフで想定した呼び出し元を取得できませんでした。")


def check(session, world: str) -> None:
    """確認用の関係を作り、MCP で照合した後に今回のデータだけを消す。"""
    from neo4j import GraphDatabase, Query

    from .ingest import world_neo4j

    if not re.fullmatch(r"mcpcheck[0-9a-f]{32}", world):
        raise _Ng("確認専用の資料フォルダを指定してください。")
    key = uuid.uuid4().hex
    callee, caller = world + ":Callee", world + ":Caller"
    env = world_neo4j._env()
    with GraphDatabase.driver(env["uri"], auth=(env["user"], env["pw"]), **graph_connection.limits()) as driver:
        created = False
        try:
            with driver.session() as db:
                db.run(Query(_CREATE, timeout=5), world=world, key=key, era=world_neo4j.GRAPH_SCHEMA_ERA,
                       caller=caller, callee=callee).consume()
            created = True
            _verify(session, callee, caller)
        finally:
            with driver.session() as db:
                removed = db.run(Query(_DELETE, timeout=5), world=world, key=key).consume().counters
                if created and (removed.nodes_deleted != 3 or removed.relationships_deleted != 1):
                    raise _Ng("確認用グラフの削除件数が一致しませんでした。")
