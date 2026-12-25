"""管理画面で、公開中の保存先と MCP の検索を同じ資料フォルダで確認する。"""
from __future__ import annotations

import time
from contextlib import ExitStack

from . import connectivity, connectivity_tools, search_diagnostics, store, worlds
from . import mcp_check_stages as trace
from .publication import answers, sources, state

_UNREGISTERED = "資料フォルダが未登録のため、資料を使う確認は未実施です。"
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


def _inspect(cid, world, publication):
    started = time.monotonic()
    try:
        data = search_diagnostics.inspect_storage(_STORES[cid], world)
        if cid == "tools_es" and data.get("source_unavailable") and publication:
            from .publication import recheck_diagnostics
            data["recheck_ref"] = recheck_diagnostics.inspect(world, publication, data["stages"])
    except PermissionError:
        raise
    except Exception:
        data = {"stages": [trace.step("保存先の確認", "incomplete",
                                     "保存先を確認できませんでした。MCP の確認結果は別に表示します。")]}
    data["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return data


def _unconfirmed(ids, reason):
    rows = connectivity_tools.rows_incomplete(reason, ids)
    for row in rows:
        row["failed_stage"] = "公開先の確認"
        trace.complete(row, trace.common("公開先の確認", reason), [], stopped=True)
    return rows


def _empty_reason(world, publication):
    registered = {row["world_id"]: row for row in store.list_worlds_db()}
    row = registered.get(world)
    if not publication and not registered and not worlds.discover_fs_world_ids_strict():
        return _UNREGISTERED
    if not row or row.get("last_doc_count") or store.ledger_stamp(world)[0]:
        return None
    live = (publication or {}).get("live", {})
    if (row.get("last_sig") or live.get("sig")) and (
            row.get("last_doc_count") != 0 or not live or state.files(world, live) != {}):
        return None
    if worlds.world_dir(world) is None:
        return None
    return "取り込み済みの資料がないため、実データの検索は未実施です。"


def run(ids, paid, uid):
    if set(ids) == {"tools_list"}:
        return connectivity_tools.run_server_checks(paid, uid=uid, ids=ids)
    world = connectivity._mcp_world()
    with ExitStack() as stack:
        try:
            publication = stack.enter_context(answers.live_read(world))
            reason = _empty_reason(world, publication) if not sources.direct_only(world) else None
        except PermissionError:
            raise
        except Exception:
            return _unconfirmed(ids, "公開中の検索データを確認できませんでした。公開状態とデータベースの接続を確認してください。")
        if sources.direct_only(world):
            return _original_checks(ids, uid, world, publication)
        unregistered = reason == _UNREGISTERED
        skipped = {cid: reason for cid in ids if cid != "tools_list" and unregistered}
        storage = {cid: _inspect(cid, None if unregistered else world, publication)
                   for cid in _STORES if cid in ids or (reason and cid == "tools_es" and "tools_embed" in ids)}
        for cid, data in storage.items():
            if reason and data.get("empty"):
                data["stages"][-1].update(status="skipped", detail=reason)
                skipped[cid] = reason
        if "tools_es" in skipped:
            skipped["tools_embed"] = reason
        seed = storage.get("tools_graph", {}).get("seed")
        rows = connectivity_tools.run_server_checks(
            paid, uid=uid, ids=ids, skipped=skipped, world=world, graph_seed=seed[0] if seed else None,
            graph_id=seed[1] if seed else None, es_sample=storage.get("tools_es", {}).get("seed"),
            es_probe=bool(storage.get("tools_es", {}).get("source_unavailable")), verify_public=True)
    for row in rows:
        cid = "tools_es" if row["id"] == "tools_embed" and reason else row["id"]
        if cid in storage:
            _merge(row, storage[cid])
    return rows


def _original_checks(ids, uid, world, publication):
    eligible = [cid for cid in ids if cid in {"tools_list", "tools_docs", "tools_read", "tools_office"}]
    blocked = [cid for cid in ids if cid not in eligible]
    reason = ("検索データを更新中です。" if publication else "旧環境の公開記録が未作成です。") + "現在の原本だけを確認できます。"
    rows = _unconfirmed(blocked, reason)
    if eligible:
        for row in connectivity_tools.run_server_checks(False, uid=uid, ids=eligible, world=world):
            row.setdefault("stages", []).insert(0, trace.step("確認範囲", "ok", reason))
            rows.append(row)
    return sorted(rows, key=lambda row: ids.index(row["id"]))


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
