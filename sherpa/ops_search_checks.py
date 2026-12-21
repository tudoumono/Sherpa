"""管理画面で、公開中の保存先と MCP の検索を同じ資料フォルダで確認する。"""
from __future__ import annotations

import time
from contextlib import nullcontext

from . import connectivity, connectivity_tools, search_diagnostics
from . import mcp_check_stages as trace
from .publication import binding, state

_STORES = {"tools_graph": "neo4j", "tools_es": "elasticsearch"}


def _merge(row, storage):
    stages = list(storage["stages"])
    search = row.get("stages") or []
    if not search:
        stage = row.get("failed_stage") or "MCP"
        search = [{"label": "MCP の検索", "status": "incomplete",
                   "detail": f"{stage} で停止しました。道具の確認結果と MCP の稼働状況を確認してください。"}]
    row["stages"] = stages + search
    row["elapsed_ms"] = (row.get("elapsed_ms") or 0) + storage["elapsed_ms"]
    failed = next((s for s in stages if s["status"] == "ng"), None)
    uncertain = next((s for s in stages if s["status"] == "incomplete"), None)
    if failed or (uncertain and row["status"] != "ng"):
        issue = failed or uncertain
        row.update(status=issue["status"], reason=issue["detail"],
                   failed_stage=issue["label"])


def run(ids, paid, uid):
    wanted = [cid for cid in _STORES if cid in ids]
    if not wanted:
        return connectivity_tools.run_server_checks(paid, uid=uid, ids=ids)
    world = connectivity._mcp_world()
    storage = {}
    try:
        publication = state.read(world)
        live = publication["live"] if publication else None
        with binding.bind(world, live) if live else nullcontext():
            for cid in wanted:
                started = time.monotonic()
                data = search_diagnostics.inspect_storage(_STORES[cid], world)
                data["elapsed_ms"] = int((time.monotonic() - started) * 1000)
                storage[cid] = data
            seed = storage.get("tools_graph", {}).get("seed")
            rows = connectivity_tools.run_server_checks(
                paid, uid=uid, ids=ids, world=world, graph_seed=seed[0] if seed else None,
                graph_id=seed[1] if seed else None, es_sample=storage.get("tools_es", {}).get("seed"),
                verify_public=True)
    except Exception:
        reason = "公開中の検索データを確認できませんでした。登録フォルダの公開状態とデータベースの接続を確認してください。"
        rows = connectivity_tools.rows_incomplete(reason, ids)
        for row in rows:
            row["failed_stage"] = "公開先の確認"
            trace.complete(row, trace.common("公開先の確認", reason), [], stopped=True)
        return rows
    for row in rows:
        if row["id"] in storage:
            _merge(row, storage[row["id"]])
    return rows
