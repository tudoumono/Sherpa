"""変更検知つきの取り込みで、署名が変わっていないときの分岐（失敗の一覧・不足分の埋め戻し・グラフと ES の直し・終わりの記録）。"""
from __future__ import annotations

import logging

from ... import build_marks, corpus_docs, es_publish, store, webhooks, worlds; from ...es import base as es_base, freshness, indices
from .. import background, graph, replace_guard, scan_backfill, ocr_text_sync, scan_pdf_ocr_status, world_neo4j
from .. import es_reflect, failure_reasons
from . import stage_progress, summaries, es_step, failed_list, graph_reflect

# MD 変換（取り込み進行ログ）は専用ログ（sherpa.ingest.convert）へまとめる（`sherpa/log_setup.py`・`derived/base.py` と同じ系統）
_log = logging.getLogger("sherpa.ingest.convert")


class _SyncRun:
    """変更検知つきの取り込み 1 回の状態（進み具合・段の時間の書き手と、途中経過）と、受付の回の終端の記録。"""

    def __init__(self, world, run_id, op):
        self.world = world
        self.run_id = run_id
        self.op = op
        self.run_progress = stage_progress._RunProgress(run_id, world, fail_note="sync 自体は継続")
        self.run_progress.attach()
        self.stage_writer = stage_progress._StageTimingWriter(run_id, world)
        stage_progress._track_stage_writer(self.stage_writer)
        self.stage_timings = self.stage_writer.timings
        self.sync_state = {"manifest": None, "counts": None, "es_summary": None}
        self.stage_writer.set_extra_provider(self.partial_snapshot)
        self.last_unchanged_es_progress_done = None
        self.es_unreachable = False

    def partial_snapshot(self) -> dict:
        sync_state = self.sync_state
        counts = sync_state["counts"]
        if counts is None and sync_state["manifest"] is not None:
            counts = summaries._counts_summary(None, sync_state["es_summary"], sync_state["manifest"], None,
                                     scan_passes=1)
        return {"counts": counts} if counts else {}

    def progress(self, stage, done=None, total=None):
        self.run_progress.set_stage(stage, done, total)

    def unchanged_es_progress(self, done, total):
        last = self.last_unchanged_es_progress_done
        if last == done:              # 同値は書かない
            return
        if done in (0, total) or last is None or done - last >= stage_progress._PROGRESS_FILE_INTERVAL:
            self.last_unchanged_es_progress_done = done
            self.progress("es_index", done=done, total=total)

    def finalize_if_unused(self, status: str, reasons: list[str] | None = None,
                           stage_timings: dict | None = None, counts: dict | None = None,
                           es_summary: dict | None = None, *, unpublished: bool = False) -> None:
        # `_run_locked` を経由しない終了点専用（呼び出し元の run_id を未消化のまま残さない）
        world, run_id, op = self.world, self.run_id, self.op
        if run_id is None:
            return
        try:
            self.stage_writer.finish()
            snap = {"changed": False}
            if reasons:
                snap["flags"] = [{"doc": None, "action": "warn", "reason": r} for r in reasons]
            # unchanged でも走査/自己修復した工程があれば、所要時間（`stage_timings`）と取得できた計数（`counts`・取れない項目はキーごと省略）を残す
            if stage_timings:
                snap["stage_timings"] = stage_timings
            if counts:
                snap["counts"] = counts
            # ES の結果がある run（張り直した・届かなかった・届かなかった後に戻った）だけ `extraction_snapshot.es` に残す（`_record` と同じキー・同じ形）。それ以外の run には置かない
            if es_summary is not None:
                snap["es"] = es_summary
            replace_guard.finish_run(world, run_id, status=status, extraction_snapshot=snap, unpublished=unpublished)
        except Exception:
            _log.warning(
                "sync の unchanged/unresolved run 確定に失敗しました（best-effort）: world=%s run_id=%s",
                world, run_id, exc_info=True)
            return
        # `_run_locked`（`_record`）を経由しないこの terminal 化でも Webhook 通知を発火する
        try:
            webhooks.notify_run_terminal(world, run_id, op, status)
        except Exception:
            _log.warning("Webhook 通知の起動に失敗しました（sync 自体は継続）: world=%s", world,
                        exc_info=True)


def _seed_failed_list(world, sig, reflect) -> None:
    """失敗の一覧の初回の記録（導入前に取り込んだ資料フォルダ）と、失敗の知らせの文書の印の確定。"""
    try:
        failed_list._seed_failed_docs_locked(world)          # 失敗の一覧の導入前に取り込んだ資料フォルダは、初回だけ派生から集めて入れる
    except Exception:
        _log.warning("失敗の一覧の初回の記録に失敗しました（次回に再試行）: world=%s", world, exc_info=True)
    if reflect:
        try:
            failed_list._settle_notice_markers(world, sig)
        except Exception:
            _log.warning("失敗の知らせの文書の印の確定に失敗しました: world=%s", world, exc_info=True)


def _backfill_missing(world, sig, manifest, row) -> None:
    # `handled` でも早期 return しない（軽量再生成が書き換えた索引元を、同じ呼び出し内の `needs_reindex` 自己修復まで届ける）
    # `last_manifest` は空の資料フォルダでは `{}` が正当な値なので、欠落の判定は `is None` で行う
    needs_manifest_backfill = row is not None and row.get("last_manifest") is None
    # `last_doc_count` が NULL の資料フォルダは、unchanged のままだと `document_count` が null のままになるためバックフィルする
    needs_doc_count_backfill = row is not None and row.get("last_doc_count") is None
    # last_scan_report も同様にバックフィルする（`scan_report()` の項目が不足する形式も `corpus_docs.scan_report_missing_fields` で検出して更新する）
    _cur_scan_report = row.get("last_scan_report") if row is not None else None
    needs_scan_report_backfill = row is not None and (
        _cur_scan_report is None or corpus_docs.scan_report_missing_fields(_cur_scan_report))
    if needs_manifest_backfill or needs_doc_count_backfill or needs_scan_report_backfill:
        # 外側の `with` で lock 保持中なので `store.world_lock` を取り直さない（再入の自己デッドロック）
        scan_backfill.backfill_unchanged(world, sig, manifest)


def _repair_graph(sr, reflect, unchanged_row):
    """グラフ修復: 世代不一致・件数スタンプ欠落・実物との件数不一致（`check_graph_counts`）を検知したら既存の派生物から作り直す（埋め込み/LLM は呼ばない）。
    例外は握りつぶさず失敗の名前を返す（`reflect=False` は Neo4j に触れないので照合も修復もしない）。"""
    world = sr.world
    graph_repair_failure = None
    if reflect:
        try:
            genv = world_neo4j._env()
            graph_repair_reason = world_neo4j.check_graph_counts(world, genv["uri"], genv["user"], genv["pw"],
                graph.applied_marks_sig(worlds.world_dir(world), world, build_marks.load(world)))
            if graph_repair_reason is not None:
                sr.stage_writer.start("graph_repair")
                graph_reflect._reflect_graph_after_rag_rewrite(world, row=unchanged_row)
        except Exception as e:
            _log.warning(
                "グラフ自己修復中に予期しない例外が発生しました: world=%s", world, exc_info=True)
            graph_repair_failure = e.__class__.__name__
    return graph_repair_failure


def _repair_es(sr, sig, unchanged_row, refresh_outcome, refresh_failure_reason, refresh_es_info):
    """ES 修復: 空/署名ズレ/埋め込みプロバイダ変更を検知して張り直す。失敗は別 run を作らず、`run_id` を渡して受付 run 自身の終端へ畳み込む。
    ES に届かない・張り直しの判定の間に ES の状態を確かめられなかった（5xx・時間切れ・429・索引が無い以外の 404）なら、張り直しも足し直しもせず、
    `sr.es_unreachable` を立てて `es: {available: false}` を残す。
    戻り値は `(es_summary, es_repair_failure, refresh_outcome, refresh_failure_reason)`。"""
    world, run_id, stage_writer, _stage_timings = sr.world, sr.run_id, sr.stage_writer, sr.stage_timings
    es_repair_failure = None
    # `_refresh_derived_representations` が既に ES 再索引を実行していれば、その結果を引き継ぐ（畳み込まないと索引件数・工程時間が欠落する）
    es_summary = refresh_es_info["summary"] if refresh_es_info is not None else None
    if refresh_es_info is not None:
        _stage_timings["es_index"] = refresh_es_info["stage_timing"]
        if es_summary.get("error") or es_summary.get("available") is not True:
            return es_summary, es_summary.get("error") or "unavailable", refresh_outcome, refresh_failure_reason
    if refresh_outcome == "rag_failed":
        return es_summary, None, refresh_outcome, refresh_failure_reason
    try:
        with es_base.watch_unconfirmed() as seen:
            stale = freshness.needs_reindex(world, sig) if es_base.available() else None
        unconfirmed = stale is None or bool(seen)
        if unconfirmed:
            sr.es_unreachable = True
            es_summary = (es_step._es_summary({"available": False}) if es_summary is None
                          else {**es_summary, "available": False})
            return es_summary, None, refresh_outcome, refresh_failure_reason
        if stale and refresh_es_info is not None:
            return {**es_summary, "error": "index_not_confirmed"}, "index_not_confirmed", refresh_outcome, refresh_failure_reason
        if stale:
            stage_writer.start("es_index")
            sr.progress("es_index", done=0, total=None)
            esr = es_step.index_world_with_human_md_holdback(
                world, content_sig=sig, run_id=run_id, row=unchanged_row,
                progress=sr.unchanged_es_progress)
            stage_writer.finish()
            refresh_outcome, refresh_failure_reason = es_reflect.settle_marker_failure(refresh_outcome, refresh_failure_reason, esr)
            if not (esr.get("available") is True and not esr.get("error")):
                es_repair_failure = esr.get("error") or "unavailable"
            es_summary = es_step._es_summary(esr)
    except background.StopRequested:                # 停止要求は `sync()` が中断として記録する
        raise
    except Exception as e:
        _log.warning(
            "ES 自己修復中に予期しない例外が発生しました: world=%s", world, exc_info=True)
        es_repair_failure = e.__class__.__name__
    if es_repair_failure is None:
        fill = es_step._fill_missing_vectors_step(world, es_publish.read_ingest_no(world))
        es_summary = es_step._with_fill(es_summary, fill, world)
        if fill and fill.get("error"):
            es_repair_failure = fill["error"]
        if es_summary is None:
            es_summary = _summary_after_unreachable(world)
    return es_summary, es_repair_failure, refresh_outcome, refresh_failure_reason


def _summary_after_unreachable(world):
    """直近の ES の記録が「届かなかった」なら、前の成功の記録（無ければ今の件数）を引き継いだ要約を返す。そうでなければ None。
    この回は張り直していないので、張り直しの統計（件数・埋め込み・所要時間・部分更新）は引き継がない。"""
    try:
        recent = store.get_recent_es_attempts(world, 1)
    except Exception:
        _log.debug("直近の ES の記録の取得に失敗しました（best-effort）: world=%s", world, exc_info=True)
        return None
    if not recent or recent[0].get("available") is not False or recent[0].get("error"):
        return None
    previous = es_step._previous_es_summary(world) or {"chunks": indices.count(world)}
    carried = {k: v for k, v in previous.items() if k not in ("embed_metrics", "update")}
    return {**carried, "available": True, "error": None, "indexed": None, "embedded": None, "reused": None,
            "embed_elapsed_ms": None}


def _finish_unchanged(sr, sig, manifest, es_summary, refresh_outcome, refresh_failure_reason,
                      graph_repair_failure, es_repair_failure) -> dict:
    """集計（counts）を取り、受付の回を終端にして、スキャン PDF の OCR の状態を反映する。前の回の片付けが失敗していれば OCR の平文の全部を照らす。"""
    world, _stage_timings = sr.world, sr.stage_timings
    # drep（office_md 段別要約）／rows（台帳）は unchanged 分岐に無いので `_counts_summary` がキーごと省略する
    _counts = summaries._counts_summary(None, es_summary, manifest, None)
    _counts["scan_passes"] = 1
    sr.sync_state["counts"], sr.sync_state["es_summary"] = _counts, es_summary
    # `refresh_outcome == "rag_failed"` は ES 自己修復の成否と独立に run を failed にする（未反映のまま `auto_published` と記録しないため）
    _finalize_reasons = []
    if refresh_outcome == "rag_failed":
        _finalize_reasons.append(f"rag_refresh_failed:{refresh_failure_reason}")
    if graph_repair_failure is not None:
        _finalize_reasons.append(f"graph_repair_failed:{graph_repair_failure}")
    if es_repair_failure is not None:
        _finalize_reasons.append(f"es_repair_failed:{es_repair_failure}")
    if _finalize_reasons:
        fill_only = (not refresh_outcome and not graph_repair_failure and
                     (es_summary or {}).get("error") in failure_reasons.VECTOR_FILL_ERRORS)
        # グラフを直せなかっただけで何も入れ替えていなければ行を残さない（次の「更新」もグラフの照合からやり直す）
        graph_only = graph_repair_failure is not None and len(_finalize_reasons) == 1
        sr.finalize_if_unused("failed", _finalize_reasons, unpublished=fill_only or graph_only,
                              stage_timings=_stage_timings, counts=_counts, es_summary=es_summary)
    elif sr.es_unreachable:
        sr.finalize_if_unused("auto_published_with_flags", ["es_unreachable"],
                              stage_timings=_stage_timings, counts=_counts, es_summary=es_summary)
    else:
        sr.finalize_if_unused("auto_published", stage_timings=_stage_timings, counts=_counts,
                              es_summary=es_summary)
    scan_pdf_ocr_status.settle(world)           # スキャン PDF の OCR の状態を失敗の一覧へ反映する（best-effort）
    ocr_text_sync.drop_if_marked(world)
    if _finalize_reasons:
        return {"world": world, "changed": False, "status": "failed", "ledger": 0,
                "flags": [{"doc": None, "action": "warn", "reason": reason} for reason in _finalize_reasons]}
    return {"world": world, "changed": False, "status": "unchanged", "ledger": 0}


def fill_only(sr, sig, manifest, previous, row):
    """公開中の本文を変えず、同じ原本と索引で不足しているベクトルだけを補う。"""
    world = sr.world
    with store.world_lock(world):
        sr.stage_writer.start("es_index")
        sr.progress("es_index")
        allowed = sig == previous and replace_guard.can_fill(row, sig)
        if not allowed:
            fill = {"error": "fill_stale"}
        elif not es_base.available():
            fill = {"error": "unavailable", "available": False}
        else:
            stale = freshness.needs_reindex(world, sig)
            if stale is not False:
                fill = {"error": "fill_stale" if stale else "unavailable"}
            else:
                replace_guard.mark_fill(row, sig, manifest)
                fill = es_step._fill_missing_vectors_step(world, es_publish.read_ingest_no(world))
                if fill.get("skipped") or (not fill.get("error") and fill.get("missing") != 0):
                    fill["error"] = "fill_incomplete"
        chunks = indices.count(world) if not fill.get("error") else None
        if chunks is None and not fill.get("error"):
            fill["error"] = "count_failed"
        prior = es_step._previous_es_summary(world) or {}
        retained = {k: prior[k] for k in ("rag_degraded", "rag_degraded_by_reason") if k in prior}
        summary = es_step._with_fill({"available": True, "chunks": chunks, **retained}, fill, world)
        error = summary.get("error")
        reasons = [f"es_repair_failed:{error}"] if error else []
        sr.finalize_if_unused("failed" if error else "auto_published", reasons,
                              stage_timings=sr.stage_timings, es_summary=summary, unpublished=bool(error) and allowed)
        return {"world": world, "changed": False, "status": "failed" if error else "unchanged", "ledger": 0}
