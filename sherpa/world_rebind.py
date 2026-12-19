"""登録先の付け替えに失敗した場合の復旧と、取り込み結果の確定。"""
from __future__ import annotations

import logging
import os


def finalize_pending_run(run_id, world_id: str, pending: dict, *, status: str | None = None,
                          extraction_snapshot: dict | None = None) -> dict:
    """`runs.full_run._run_locked(..., finalize=False)` の保留分（`_pending_finalize`）を使って、受付 run の確定を一度だけ行う（`rebind` の最終結末が判明してからまとめて書く）。
    `status`／`extraction_snapshot` を渡すと保留分のその値だけ上書きする。他フィールドは保留分のまま温存する（Graph 件数等を NULL で消さない）。
    """
    from . import store, webhooks
    st = status if status is not None else pending.get("status", "failed")
    snap = extraction_snapshot if extraction_snapshot is not None else pending.get("extraction_snapshot")
    if pending.get("confirm_sig") is not None:
        from .ingest import replace_guard
        drop = replace_guard.final_check(replace_guard.row_for_run(world_id, run_id)) if st.startswith("auto_published") else None
        rec = store.finish_ingest_run_and_confirm_world(
            run_id, world_id, status=st, extraction_snapshot=snap,
            published_snapshot=pending.get("published_snapshot"),
            source_doc_ids=pending.get("source_doc_ids"),
            sig=pending["confirm_sig"], manifest=pending.get("confirm_manifest"),
            doc_count=pending.get("confirm_doc_count"), scan_report=pending.get("confirm_scan_report"),
            resolve_sig=pending.get("confirm_resolve_sig"), drop=drop,
            **({"failed_docs": pending["failed_docs"]} if pending.get("failed_docs") is not None else {}))
        if pending.get("failed_docs") is not None:
            from .ingest.runs import failed_list
            failed_list._write_failed_docs_marker(world_id)
    else:
        rec = store.finish_ingest_run(
            run_id, status=st, extraction_snapshot=snap,
            published_snapshot=pending.get("published_snapshot"),
            source_doc_ids=pending.get("source_doc_ids"))
    # rebind の内部多段は terminal 化がここ 1 回だけなので、通知もここ 1 点に集約する
    try:
        # `source_doc_ids` の空リスト（0 件・既知）と None（未算出）を区別する
        ids = pending.get("source_doc_ids")
        doc_count = len(ids) if ids is not None else None
        webhooks.notify_run_terminal(world_id, run_id, "rebind", st, doc_count=doc_count)
    except Exception:
        logging.getLogger(__name__).warning(
            "Webhook 通知の起動に失敗しました（rebind 自体は継続）: world_id=%s", world_id, exc_info=True)
    return rec


_REBIND_PENDING_FALLBACK = {
    "status": "failed", "extraction_snapshot": {}, "published_snapshot": None,
    "source_doc_ids": None, "confirm_sig": None, "confirm_manifest": None,
    "confirm_doc_count": None, "confirm_scan_report": None}


def _select_rebind_pending(recovery_pending: dict | None, attempt_pending: dict | None) -> dict:
    """rebind 失敗確定に使う保留分（`_pending_finalize`）を選ぶ。新 root 試行・旧 root 復旧のどちらが Graph へ反映済みか（`published_snapshot is not None`）を最優先する。
    優先順位: ① 復旧が反映済みなら復旧 ② 復旧が未反映で新 root 試行が反映済みなら新 root 試行 ③ どちらも未反映なら復旧 ④ 復旧の情報が無ければ新 root 試行 ⑤ どちらも無ければ最小限のフォールバック。
    """
    if recovery_pending is not None and recovery_pending.get("published_snapshot") is not None:
        return recovery_pending
    if attempt_pending is not None and attempt_pending.get("published_snapshot") is not None:
        return attempt_pending
    if recovery_pending is not None:
        return recovery_pending
    if attempt_pending is not None:
        return attempt_pending
    return dict(_REBIND_PENDING_FALLBACK)


def _renumber_for_recovery(world_id: str, run_id) -> None:
    """付け替えが失敗して旧 root から作り直す前に、失敗した試行の番号・原本の確定を捨てて、新しい番号で始め直す。"""
    from .ingest import replace_guard
    from .store import replace_rows
    with replace_guard.held_row(world_id, run_id) as row:
        replace_rows.renumber(row)


def restore_previous_world(world_id, old, der, backup, *, reflect, run_id, on_run_id):
    """付け替え失敗時に以前の登録先と派生物を復元し、再構築の結果を返す。"""
    import shutil
    from . import store
    from .ingest.runs import full_run

    defer_finalize = run_id is not None
    bind_restored = False
    try:
        store.restore_bind_invalidate_sig(
            world_id, old["root_path"],
            label=old.get("label"), storage_mode=old.get("storage_mode"))
        bind_restored = True
    except Exception:
        pass
    # ② ③ は bind が旧へ戻った時だけ行う（bind 未復元で旧派生を戻すと新 root に旧派生が混入する）
    recovery_pending = None
    recovery_ok = False
    if bind_restored:
        if backup is not None:
            try:
                shutil.rmtree(der, ignore_errors=True)  # 途中まで作った新派生を捨てる
                os.replace(backup, der)  # 旧派生を完全復元
            except Exception:
                pass
        try:
            _renumber_for_recovery(world_id, run_id)
            # 旧 root から即時再構築（Neo4j を旧へ戻す）。署名の確定／無効化は `_run_locked` 内部が行う（戻り値の sig 系は参照しない）
            res2 = full_run._run_locked(world_id, reflect=reflect,
                                      created_by="admin",
                                      run_id=run_id, on_run_id=on_run_id, finalize=not defer_finalize,
                                      op="rebind")
            # 全文検索の索引を作り直せなかった復旧は「戻せた」と扱わない。
            recovery_ok = res2["status"] != "failed" and not any(
                str(f.get("reason") or "").startswith("es_index_failed")
                for f in res2.get("flags") or [] if isinstance(f, dict))
            if defer_finalize:
                recovery_pending = res2.get("_pending_finalize")
        except Exception as e2:
            if defer_finalize:
                recovery_pending = getattr(e2, "_sherpa_ingest_run_pending", None)
    return bool(bind_restored and recovery_ok), recovery_pending


def record_failure(world_id, run_id, error, recovery_pending, attempt_pending):
    """復旧結果に応じて受付済みの取り込みを一度だけ失敗として確定する。"""
    reason = ("rebind_failed_rolled_back" if error._sherpa_rebind_restored
             else "rebind_rollback_failed")
    pending = _select_rebind_pending(recovery_pending, attempt_pending)
    snap = dict(pending.get("extraction_snapshot") or {})
    snap["flags"] = list(snap.get("flags", [])) + [
        {"doc": None, "action": "blocked", "reason": reason}]
    try:
        finalize_pending_run(run_id, world_id, pending, status="failed",
                              extraction_snapshot=snap)
        error._sherpa_ingest_run_recorded = True
        from .ingest import scan_pdf_ocr_status
        scan_pdf_ocr_status.settle(world_id)
    except Exception:
        logging.getLogger(__name__).warning(
            "rebind 失敗の run 記録に失敗しました（best-effort）: world_id=%s",
            world_id, exc_info=True)
