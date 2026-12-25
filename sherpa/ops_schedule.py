"""動作確認で共通の接続先・取り込みワーカーを使う項目は重ねない。"""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context

_LIMIT = 3
_TARGETS = {
    "api.elasticsearch": {"es"},
    "api.neo4j": {"graph"},
    "api.postgres": {"postgres"},
    "api.store_roundtrip_postgres": {"postgres"},
    "ingest.elasticsearch": {"ingest", "es"},
    "ingest.neo4j": {"ingest", "graph"},
    "ingest.postgres": {"ingest", "postgres"},
    "ingest.store_roundtrip_postgres": {"ingest", "postgres"},
    "ingest.store_roundtrip_es": {"ingest", "es"},
    "ingest.store_roundtrip_graph": {"ingest", "graph"},
    "mcp.sample_read": {"mcp"},
    "mcp.sample_graph": {"mcp", "graph"},
    "mcp.tools_list": {"mcp"},
    "mcp.tools_docs": {"mcp"},
    "mcp.tools_read": {"mcp"},
    "mcp.tools_office": {"mcp"},
    "mcp.tools_es": {"mcp", "es"},
    "mcp.tools_graph": {"mcp", "graph"},
}


def _next(pending, active):
    busy = set()
    for item in active.values():
        if item["id"] not in _TARGETS:
            return None
        busy.update(_TARGETS[item["id"]])
    for item in pending:
        targets = _TARGETS.get(item["id"])
        # 課金経路と依存先が未整理の項目は単独で実行する。
        if not targets:
            return item if not active else None
        if targets.isdisjoint(busy):
            return item
        busy.update(targets)
    return None


def run(selected, begin, check, record):
    """最大3件を実行し、進捗・監査は呼び出し側のスレッドで更新する。"""
    pending = list(selected)
    active = {}
    failure = None
    with ThreadPoolExecutor(max_workers=_LIMIT, thread_name_prefix="ops-check") as pool:
        while pending or active:
            while len(active) < _LIMIT and (item := _next(pending, active)):
                if any(f.done() and f.exception() is not None for f in active):
                    break
                if not begin([*active.values(), item]):
                    pending.clear()
                    break
                pending.remove(item)
                active[pool.submit(copy_context().run, check, item)] = item
            if active:
                finished, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in finished:
                    active.pop(future)
                    if error := future.exception():
                        pending.clear()
                        failure = failure or error
                    else:
                        record(future.result(), list(active.values()))
    if failure:
        raise failure
