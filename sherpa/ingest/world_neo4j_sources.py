"""取り込み後に変わった原本の節点・辺を集約や件数制限の前に外す。"""
from __future__ import annotations

import json
from pathlib import PurePosixPath

from .archive_extract import archive_kind
from .build_link import is_build_definition
from .periods import is_change_list


def _roots(changed):
    roots = set()
    for rel in changed:
        path = PurePosixPath(rel)
        # 期の決定やビルドの解決に使った資料は、個々の辺に出所が残らない場合がある。
        if is_change_list(rel) or is_build_definition(rel) or archive_kind(rel):
            if len(path.parts) < 2:
                return None
            rel = path.parts[0]
        roots.add(rel)
    return sorted(roots)


def graph_withheld(world: str, sp) -> bool:
    """原本の照合不能、または差分の影響が選択範囲全体に及ぶ場合はグラフを使わない。"""
    from ..publication.sources import graph_excluded as excluded

    changed = excluded(world)
    if not changed:
        return changed is None
    roots = _roots(changed)
    if roots is None:
        return True
    prefixes = list(sp)
    blocked = set(roots)
    return bool(prefixes) and all(
        prefix in blocked or any(str(parent) in blocked for parent in PurePosixPath(prefix).parents)
        for prefix in prefixes
    )


def _clean(var, edge):
    main, others = ("doc", "binding_paths") if edge else ("path", "membership_paths")
    paths = f"[{var}.{main}] + coalesce({var}.{others},[])"
    return (
        f"none(src IN {paths} WHERE src IS NOT NULL AND "
        "(src IN $stale_paths OR any(pre IN $stale_prefixes WHERE src STARTS WITH pre))) "
        f"AND coalesce({var}.sources_overflow_count,0)=0 "
        f"AND ({var}.sources IS NULL OR none(raw IN $stale_json WHERE {var}.sources CONTAINS raw))"
    )


def filter_read(cypher: str, params: dict, changed: frozenset[str] | None) -> str | None:
    """保存世代を照合する各箇所で、同じ変数の出所も確認する。"""
    from .world_neo4j import _generation_pred

    if changed is None:
        return None
    if not changed:
        return cypher
    roots = _roots(changed)
    if not roots:
        return None
    if ":Entity" not in cypher:
        # 世代・取り込み番号・件数だけの照会は資料の内容を返さない。
        if cypher in {
            "MATCH (m:SherpaMeta {world_id:$w}) RETURN coalesce(m.generation,m.active_generation) AS g, "
            "m.node_count AS nc, m.edge_count AS ec, m.schema_era AS era",
            "MATCH (m:SherpaMeta {world_id:$w}) RETURN m.ingest_no AS n",
            "MATCH (m:SherpaMeta {world_id:$w}) RETURN m.plugin_failures AS pf",
            "MATCH (m:SherpaMeta {world_id:$w}) RETURN m.unparsed_sources AS us",
        }:
            return cypher
        return None
    if "n.latest IS NOT NULL" in cypher and "RETURN 1 AS x LIMIT 1" in cypher:
        return cypher
    original = cypher
    for var in ("a", "nb", "n", "m", "s", "d", "t", "e", "r"):
        generation = _generation_pred(var)
        if generation in cypher:
            clean = _clean(var, var in {"e", "r"})
            if var == "n" and "n.unresolved_names IS NOT NULL" in cypher:
                # 候補のパスは5件までしか保存されず、件数だけが残る場合もある。
                params["stale_systems"] = sorted({p.split("/", 1)[0] for p in changed if "/" in p})
                params["stale_root"] = any("/" not in p for p in changed)
                clean += (" AND none(raw IN $stale_json WHERE n.unresolved CONTAINS raw)"
                          " AND NOT (CASE WHEN n.path CONTAINS '/' THEN split(n.path,'/')[0] IN $stale_systems"
                          " ELSE $stale_root END)")
            cypher = cypher.replace(generation, f"({generation} AND {clean})")
    if cypher == original:
        return None
    params.update(stale_paths=roots, stale_prefixes=[p + "/" for p in roots],
                  stale_json=[json.dumps(p, ensure_ascii=False)[:-1] + end for p in roots for end in ('"', '/')])
    return cypher
