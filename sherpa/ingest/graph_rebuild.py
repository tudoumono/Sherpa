"""管理者が公開中のグラフだけを作り直し、同じ公開先を MCP から確認する。"""
from __future__ import annotations

import logging
import threading
import time
from contextlib import ExitStack, nullcontext

import psycopg
from fastapi import HTTPException

from sherpa import ops_search_checks, store
from sherpa.publication import binding, state
from sherpa.store import replace_rows

from . import graph_ledger_rebuild, replace_guard, resolve_settings, source_guard, source_scan
from .runs import graph_reflect

_log = logging.getLogger(__name__)
_lock = threading.Lock()
_results = {}
_READ_WAIT_SECONDS = 10


class Blocked(Exception):
    """管理者に伝える固定文の停止理由。"""


def _target(world):
    publication = state.read(world)
    return publication["live"]["id"] if publication else None


def latest(world):
    with _lock:
        saved = _results.get(world)
    if saved and saved[0] == _target(world):
        return saved[1]
    return {"status": "idle", "message": ""}


def start(world, uid, tasks):
    target = _target(world)
    with _lock:
        current = _results.get(world)
        if current and current[1]["status"] in {"queued", "running"}:
            if current[0] != target:
                raise HTTPException(409, "公開先が変わりました。再構築の終了をお待ちください。")
            return current[1]
        store.audit(uid, "graph_rebuild_start", "world", world)
        queued = {"status": "queued", "message": "グラフの再構築を受け付けました。"}
        tasks.add_task(_run, world, uid, target)
        _results[world] = (target, queued)
        return queued


def _publish(world, target, result):
    with _lock:
        _results[world] = (target, result)


def _snapshot(world, live):
    record = store.get_world(world)
    if not record or resolve_settings.pending(record):
        raise Blocked("登録フォルダと未反映の解決設定を確認してください。")
    previous = (state.files(world, live) if live else None) or record.get("last_manifest")
    snapshot = source_scan.world_state(world)
    sig, files = snapshot
    if not files or not sig or not snapshot.scan.walk.complete or any(None in v for v in files.values()):
        raise Blocked("原本の一覧を確認できません。参照先と読み取り権限を確認してください。")
    # 解析器の更新だけでも署名が変わるので、保存した原本の明細で照合する。
    if previous:
        if previous.keys() != files.keys() or any(previous[k][:3] != v for k, v in files.items()):
            raise Blocked("公開時と原本の一覧または更新日時が異なります。復元した資料を確認してください。")
    elif sig != record.get("last_sig"):
        raise Blocked("取り込み済みの資料と原本の一致を確認できません。")
    return sig


def _rebuild(world, live):
    with store.world_lock(world, timeout_ms=3000):
        sig = _snapshot(world, live)
        settings = {"graph": source_guard.graph_settings(world)}

        def check(row, item):
            if source_scan.world_signature(world) != sig or source_guard.graph_settings(world) != settings["graph"]:
                raise replace_rows.SourceChanged("グラフの再構築中に原本か設定が変更されました。")

        with replace_rows.begin_rewrite(world, settings, targets=("graph",)) as row:
            if row is None:
                raise Blocked("未完了の取り込みがあります。取り込み状況を確認してください。")
            row = replace_rows.attach_check(row, check)
            try:
                counts = graph_reflect._reflect_graph_after_rag_rewrite(world, row=row)
                drop = replace_guard.final_check(row)
                if drop is None:
                    raise Blocked("グラフの切り替え記録を確認できません。取り込み状況を確認してください。")
            except (Exception, replace_rows.ReplaceAborted):
                current = replace_rows.read_row(row.id)
                if current and current.items == {"graph": replace_rows.ITEM_PENDING}:
                    replace_rows.drop_own(replace_rows.make_drop(row))
                raise
            replace_rows.drop_own(drop)
            return counts


def _acquire_slot(stack, world, slot, target):
    # 一覧の読み込みなどの短い競合だけを待つ。書き換え開始後は再試行しない。
    deadline = time.monotonic() + _READ_WAIT_SECONDS
    while True:
        try:
            stack.enter_context(binding.exclusive(world, slot))
            return
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Blocked("公開中の検索データが使用中です。資料一覧の読み込みや検索が終わってから再実行してください。") from exc
            _publish(world, target, dict(status="running", message="検索データの使用が終わるのを待っています。"))
            time.sleep(min(0.5, remaining))


def _process(world, uid, target):
    with ExitStack() as publication:
        try:
            _, data = publication.enter_context(state.locked(world, initialize=False))
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            raise Blocked("公開操作が進行中です。「検索データの公開」で処理の終了を確認してから再実行してください。") from exc
        live = data["live"] if data else None
        if (data and (data["busy"] or live["status"] != "ready")) or (live and live["id"]) != target:
            raise Blocked("公開先が変更されたか、公開処理が未完了です。公開状態を確認してください。")
        with ExitStack() as locks:
            _acquire_slot(locks, world, live["slot"] if live else "A", target)
            if live:
                locks.enter_context(binding.bind(world, live))
            _publish(world, target, dict(status="running", message="原本を確認し、グラフを作り直しています。"))
            nodes, edges = _rebuild(world, live)
        result = dict(rebuilt=True, nodes=nodes, edges=edges)
        _publish(world, target, dict(result, status="running", message="MCP から検索しています。"))
        try:
            with binding.bind(world, live) if live else nullcontext():
                row = ops_search_checks.verify_graph_only(world, uid)
            ok = row["status"] == "ok"
            return dict(result, status="completed" if ok else "incomplete", stages=row["stages"],
                        message="起点と1段先の影響先を確認しました。" if ok else
                        row.get("reason") or "MCP の検索結果を確認できませんでした。")
        except Exception as exc:
            _log.warning("Graph verification: %s", type(exc).__name__)
            return dict(result, status="incomplete", message="MCP の接続とグラフ検索の動作確認を行ってください。")


def _run(world, uid, target):
    _publish(world, target, {"status": "running", "message": "公開先を確認しています。"})
    try:
        result = _process(world, uid, target)
    except (Exception, replace_rows.ReplaceAborted) as exc:
        _log.warning("Graph rebuild: %s", type(exc).__name__)
        message = "再構築を完了できません。Neo4j の接続と取り込み状況を確認してください。"
        if isinstance(exc, Blocked):
            message = str(exc)
        elif isinstance(exc, psycopg.errors.LockNotAvailable):
            message = "データベースのロック待ちが時間切れになりました。取り込みや更新の終了後に再実行してください。"
        elif isinstance(exc, HTTPException):
            message = f"再構築中に処理が拒否されました（HTTP {exc.status_code}）。公開先と処理履歴を確認してください。"
        elif isinstance(exc, (graph_ledger_rebuild.RebuildBlocked, replace_rows.SourceChanged)):
            message = "原本または設定が変わったか、読み取れない資料があります。"
        result = dict(status="failed", message=message)
    _publish(world, target, result)
    store.audit(uid, "graph_rebuild_finish", "world", world, detail={"status": result["status"]})
