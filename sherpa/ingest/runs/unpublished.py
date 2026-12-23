"""非公開の索引の並行構築と、公開に進めない場合の記録・後始末。"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, wait
from contextvars import copy_context

from ... import worlds
from ...es import checkpoints
from .. import background, substage, world_neo4j
from ..derived import publish
from ..run_flags import office_flags as _office_flags
from . import es_step, summaries

_log = logging.getLogger("sherpa.ingest.convert")


def build_indexes(rs, write_graph, build_es) -> dict | None:
    """台帳下書きと停止確認の後、非公開の2系統だけを並行して作る。終端記録・公開は合流後。"""
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="graph-write") as pool:
        with substage.log_only():
            graph_job = pool.submit(copy_context().run, write_graph, rs)
        with checkpoints.watch_graph(graph_job):
            stop = build_es(rs)
        if wait([graph_job], timeout=0.5).not_done:
            with substage.step("neo4j_load", "Neo4j への反映を待っています"):
                failure = graph_job.result()
        else:
            failure = graph_job.result()
    if stop is not None or background.stop_requested():
        if failure is not None:
            return graph_failed(rs, failure, interrupted=True, stop=stop)
        return rs.record("failed", interrupted=True, extra_flags=_office_flags(rs.drep), drep=rs.drep, stop=stop)
    if failure is not None:
        return graph_failed(rs, failure)
    return None


def discard_unpublished(rs) -> None:
    """公開しないまま回を終えるとき、作ったステージングと付け替えていない索引を捨てる（公開中には触れない）。
    グラフの書いた世代は次の書き込みが消す。"""
    if rs.derived_staged:
        rs.derived_staged = False
        publish.discard_staging(worlds.derived_md_dir(rs.world))
    held, rs.es_held = rs.es_held, None
    if held is not None:
        try:
            held.discard()
        except Exception:
            _log.warning("付け替えていない索引を捨てられませんでした（次の作り直しの前に消します）: world=%s", rs.world, exc_info=True)


def graph_failed(rs, e: Exception, *, interrupted=False, stop=None) -> dict:
    """グラフの書き込み・切り替えの失敗を記録して回を終える。理由に接続先（ホスト:ポート・認証情報は含めない）と、メモリ不足なら上げる設定名を添える。"""
    target = summaries._target_of(rs.neo4j_env["uri"] if rs.neo4j_env else "")
    mem = world_neo4j.is_memory_pool_error(e)
    name = world_neo4j.MEMORY_POOL_ERROR if mem else e.__class__.__name__
    reason = f"graph_reflect_failed:{name}@{target}" + (f"（{world_neo4j.MEMORY_POOL_HINT}）" if mem else "")
    flags = [{"doc": None, "action": "blocked", "reason": reason}]
    es = es_step._es_summary(rs.esr)
    if es["error"]:
        flags.append({"doc": None, "action": "warn", "reason": f"es_index_failed:{es['error']}"})
    if rs.es_held is not None:
        es["built_unpublished"] = True
    return rs.record("failed", extra_flags=flags, interrupted=interrupted, stop=stop,
                     drep=rs.drep, es_summary=es,
                     neo4j_summary={"error": f"{name}@{target}",
                                   **({"hint": world_neo4j.MEMORY_POOL_HINT} if mem else {}),
                                   "duration_sec": round(rs.neo4j_duration_sec, 3)})
