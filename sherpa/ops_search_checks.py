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
    if storage.get("recheck_ref"):
        row["recheck_ref"] = storage["recheck_ref"]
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
                if cid == "tools_es" and data.get("source_unavailable") and live:
                    from .publication import recheck_diagnostics
                    data["recheck_ref"] = recheck_diagnostics.inspect(world, publication, data["stages"])
                data["elapsed_ms"] = int((time.monotonic() - started) * 1000)
                storage[cid] = data
            seed = storage.get("tools_graph", {}).get("seed")
            rows = connectivity_tools.run_server_checks(
                paid, uid=uid, ids=ids, world=world, graph_seed=seed[0] if seed else None,
                graph_id=seed[1] if seed else None, es_sample=storage.get("tools_es", {}).get("seed"),
                es_probe=bool(storage.get("tools_es", {}).get("source_unavailable")), verify_public=True)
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


def verify_graph_only(world: str, uid: str) -> dict:
    """呼び出し側で固定した公開先の起点と、MCP で取得した起点・影響先を照合する。"""
    started = time.monotonic()
    storage = search_diagnostics.inspect_storage("neo4j", world)
    storage["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    seed = storage.get("seed")
    if seed:
        row, = connectivity_tools.run_server_checks(
            uid=uid, ids=["tools_graph"], world=world, graph_seed=seed[0], graph_id=seed[1],
            verify_public=True, store_only=True)
    else:
        for step in storage["stages"]:
            if step["label"] == "グラフ" and step["status"] == "ng":
                step["status"] = "incomplete"
        reason = "公開中の起点を取得できないため、MCP の検索は未実施です。"
        row, = connectivity_tools.rows_incomplete(reason, ["tools_graph"])
        row["stages"] = [trace.step("MCP の検索", "skipped", reason)]
    _merge(row, storage)
    return row


def verify_es_only(world: str, uid: str) -> dict:
    """呼び出し側で固定した公開先の資料と MCP のキーワード検索結果を照合する。"""
    started = time.monotonic()
    storage = search_diagnostics.inspect_storage("elasticsearch", world)
    storage["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    seed = storage.get("seed")
    if seed:
        row, = connectivity_tools.run_server_checks(
            uid=uid, ids=["tools_es"], world=world, es_sample=seed,
            verify_public=True, store_only=True)
    else:
        reason = "公開中の索引から照合する資料を選べないため、MCP の検索は未実施です。"
        row, = connectivity_tools.rows_incomplete(reason, ["tools_es"])
        row["stages"] = [trace.step("MCP の検索", "skipped", reason)]
    _merge(row, storage)
    return row
