"""管理者が公開中のグラフだけを作り直し、同じ公開先を MCP から確認する。"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from contextlib import ExitStack, nullcontext

import psycopg
from fastapi import HTTPException

from sherpa import ops_search_checks, store, update_wait
from sherpa.publication import binding, graph_sources, manifest, progress, sources, state
from sherpa.store import replace_rows

from . import graph_ledger_rebuild, replace_guard, resolve_settings, source_guard, source_scan, substage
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
        if saved[1]["status"] == "running":
            return dict(saved[1], message=progress.message(world, "graph") or saved[1]["message"])
        return saved[1]
    return {"status": "idle", "message": ""}


def start(world, uid, tasks, current_id=None, request_id=None):
    """受け付けた時点から処理の終わりまで、更新前の待機の対象に数える。"""
    with ExitStack() as held:
        held.enter_context(update_wait.synchronous_work(publication=world))
        return _accept(world, uid, tasks, current_id, request_id, held)


def _accept(world, uid, tasks, current_id, request_id, held):
    target = _target(world)
    if current_id is not None and current_id != target:
        raise HTTPException(409, "公開先が変わりました。画面を更新してください。")
    with _lock:
        current = _results.get(world)
        if current and current[1]["status"] in {"queued", "running"}:
            if request_id and current[1].get("request_id") != request_id:
                raise HTTPException(409, "別のグラフ再構築が実行中です。終了後にお試しください。")
            if current[0] != target:
                raise HTTPException(409, "公開先が変わりました。再構築の終了をお待ちください。")
            return current[1]
        store.audit(uid, "graph_rebuild_start", "world", world)
        queued = {"request_id": request_id or uuid.uuid4().hex, "status": "queued",
                   "message": "グラフの再構築を受け付けました。"}
        tasks.add_task(_run, world, uid, target, bool(current_id), held.pop_all())
        _results[world] = (target, queued)
        return queued


def _publish(world, target, result):
    if result["status"] == "running":
        progress.report(result["message"])
    with _lock:
        previous = _results.get(world)
        if previous and previous[0] == target:
            result["request_id"] = previous[1].get("request_id")
        _results[world] = (target, result)


def _snapshot(world, live, direct=None):
    record = store.get_world(world)
    if not record or resolve_settings.pending(record):
        raise Blocked("登録フォルダと未反映の解決設定を確認してください。")
    snapshot = source_scan.world_state(world, progress=progress.counter("原本の一覧を確認中"))
    sig, files = snapshot
    if not files or not sig or not snapshot.scan.walk.complete or any(None in v for v in files.values()):
        raise Blocked("原本の一覧を確認できません。参照先と読み取り権限を確認してください。")
    if live and direct is not None:
        access = manifest.reading_conditions(world, snapshot.scan.walk.root)
        if live.get("access") and access != live["access"]:
            raise Blocked("登録先または読み取り条件が変更されています。原本の再照合が可能か動作確認で調べてください。")
        if not live.get("access") or sig != live.get("verified_source_sig", live.get("sig")):
            direct.update(id=live["id"], sig=sig, access=access)
        return sig
    # 公開先を明示しない従来の呼び出しでは原本変更を許可しない。
    previous = (state.files(world, live) if live else None) or record.get("last_manifest")
    if previous:
        if previous.keys() != files.keys() or any(previous[k][:3] != v for k, v in files.items()):
            raise Blocked("公開時と原本の一覧または更新日時が異なります。復元した資料を確認してください。")
    elif sig != record.get("last_sig"):
        raise Blocked("公開時と前回取り込み時のファイル明細がなく、原本の識別情報も一致しません。"
                      "移行元の公開記録を確認してください。")
    return sig


def _rebuild(world, live, direct, before_direct, undo_direct):
    with store.world_lock(world, timeout_ms=3000):
        sig = _snapshot(world, live, direct)
        settings = {"graph": source_guard.graph_settings(world)}

        def check(row, item):
            final = source_scan.world_state(world, progress=progress.counter("原本の変更を再確認中"))
            if (final[0] != sig or not final.scan.walk.complete or source_guard.graph_settings(world) != settings["graph"]
                    or (direct and manifest.reading_conditions(world, final.scan.walk.root) != direct["access"])):
                raise replace_rows.SourceChanged("グラフの再構築中に原本か設定が変更されました。")

        with replace_rows.begin_rewrite(world, settings, targets=("graph",)) as row:
            if row is None:
                raise Blocked("未完了の取り込みがあります。取り込み状況を確認してください。")
            row = replace_rows.attach_check(row, check)
            try:
                if direct:
                    before_direct()
                with substage.observe(progress.report), sources.originals_only(world) if direct else nullcontext():
                    counts = graph_reflect._reflect_graph_after_rag_rewrite(world, row=row)
                drop = replace_guard.final_check(row)
                if drop is None:
                    raise Blocked("グラフの切り替え記録を確認できません。取り込み状況を確認してください。")
            except (Exception, replace_rows.ReplaceAborted):
                current = replace_rows.read_row(row.id)
                if current and current.items == {"graph": replace_rows.ITEM_PENDING} and not current.old_things:
                    replace_rows.drop_own(replace_rows.make_drop(row))
                    if direct:
                        undo_direct()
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


def _process(world, uid, target, allow_current=False):
    with ExitStack() as publication:
        try:
            conn, data = publication.enter_context(state.locked(world, initialize=False))
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            raise Blocked("公開操作が進行中です。「検索データの公開」で処理の終了を確認してから再実行してください。") from exc
        live = data["live"] if data else None
        if (data and (data["busy"] or live["status"] != "ready")) or (live and live["id"]) != target:
            raise Blocked("公開先が変更されたか、公開処理が未完了です。公開状態を確認してください。")
        if conn.execute("SELECT 1 FROM ingest_runs WHERE version=%s AND status IN ('queued','extracting') LIMIT 1",
                        (world,)).fetchone():
            raise Blocked("取り込みの受付中または実行中です。完了後にグラフを更新してください。")
        with ExitStack() as locks:
            _acquire_slot(locks, world, live["slot"] if live else "A", target)
            if live:
                locks.enter_context(binding.bind(world, live))
            _publish(world, target, dict(status="running", message="原本を確認し、グラフを作り直しています。"))
            direct = {} if allow_current else None

            was_pending = bool(live and live.get("graph_pending"))

            def before_direct():
                live["graph_pending"] = True
                state.save(conn, data, uid, "graph_from_originals_start")

            def undo_direct():
                # 切り替えていないグラフは、始める前と同じ条件で使える
                if live.get("graph_pending") and not was_pending:
                    live.pop("graph_pending")
                    state.save(conn, data, uid, "graph_from_originals_undo")

            nodes, edges = _rebuild(world, live, direct, before_direct, undo_direct)
            if direct:
                direct["generation"] = graph_sources.generation(world)
                if not direct["generation"]:
                    raise Blocked("グラフの保存世代を確認できません。Neo4j の状態を確認してください。")
                live.pop("graph_pending", None)
                live["graph_source"] = direct
                state.save(conn, data, uid, "graph_from_originals")
            elif live and (live.get("graph_source") or live.get("graph_pending")):
                live.pop("graph_source", None)
                live.pop("graph_pending", None)
                state.save(conn, data, uid, "graph_from_publication")
        result = dict(rebuilt=True, nodes=nodes, edges=edges)
        _publish(world, target, dict(result, status="running", message="MCP から検索しています。"))
        try:
            with binding.bind(world, live) if live else nullcontext():
                row = ops_search_checks.verify_graph_only(world, uid)
            ok = row["status"] == "ok"
            result = dict(result, status="completed" if ok else "incomplete", stages=row["stages"],
                        message="起点と1段先の影響先を確認しました。" if ok else
                        row.get("reason") or "MCP の検索結果を確認できませんでした。")
            if direct:
                result["message"] += " 現在の原本だけで作成しました。過去の変換済み文書と展開済み資料は含みません。全文検索は更新していません。"
            return result
        except Exception as exc:
            _log.warning("Graph verification: %s", type(exc).__name__)
            return dict(result, status="incomplete", message="MCP の接続とグラフ検索の動作確認を行ってください。")


def _run(world, uid, target, allow_current, held):
    _publish(world, target, {"status": "running", "message": "公開先を確認しています。"})
    try:
        with held, progress.track(world, "graph"):
            result = _process(world, uid, target, allow_current)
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
