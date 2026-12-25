"""取り込み 1 回（`full_run._run_locked_body_impl`）の状態と、段をまたぐ記録（進み具合・段の時間・終端の記録）。"""
from __future__ import annotations

import logging

from ... import store, webhooks
from .. import replace_guard, resource_meter
from ..failed_docs_derive import failed_doc_reasons as _failed_doc_reasons
from . import stage_progress, summaries, failed_list

# MD 変換（取り込み進行ログ）は専用ログ（sherpa.ingest.convert）へまとめる（`sherpa/log_setup.py`・`derived/base.py` と同じ系統）
_log = logging.getLogger("sherpa.ingest.convert")


class _RunState:
    """取り込み 1 回の間に持ち回る値。段の関数がこの属性を読み書きする（代入し直す値も、ここの属性が常に最新）。"""

    def __init__(self, world, replace_row, reflect, run_id, op, finalize):
        self.world = world
        self.replace_row = replace_row
        self.reflect = reflect
        self.run_id = run_id
        self.op = op
        self.finalize = finalize
        self.stage_state = {"manifest": None, "drep": None, "es_summary": None,
                            "rows": None, "nodes": None, "edges": None}
        self.stage_writer = stage_progress._StageTimingWriter(run_id, world)
        stage_progress._track_stage_writer(self.stage_writer)
        self.stage_writer.set_extra_provider(self.partial_stage_snapshot)
        self.stage_timings = self.stage_writer.timings
        self.run_progress = stage_progress._RunProgress(run_id, world, fail_note="取り込み自体は継続")
        self.run_progress.attach()
        resource_meter.begin()
        self.applied_resolve_sig = None
        self.sig = None
        self.manifest = None
        self.walk = None
        self.nodes, self.edges, self.flags, self.rows = [], [], [], []   # 台帳行は派生 MD の作成後に確定する
        self.rows_known = False                                          # 台帳が確定したか（確定前の失敗 run は counts.targeted を出さない）
        self.archive_errors = []
        self.build_report = None
        self.mention_tops = None         # 組んだときの言及の辞書の控え（`world_graph.mention_capture`・組まなかったら None）
        self.drep = None
        self.ledger_done = False
        self.n = 0
        self.m = 0
        self.neo4j_duration_sec = 0.0
        self.written = 0
        self.extra = []
        self.esr = None
        self.window_open = False         # 公開の窓に入った（ここから先の失敗は、入れ替えの行を残して次の回が受け継ぐ）
        self.derived_staged = False      # 派生のステージングを作り、まだ公開も破棄もしていない
        self.route_drift = False
        self.neo4j_env = None
        self.graph_draft = None          # 書いて、まだ切り替えていないグラフの世代
        self.early_embed = None          # MD 化と並行した埋め込み（`es.embed_early`）
        self.es_held = None              # 作って、まだ別名を付け替えていない索引
        self.derived_published = self.graph_switched = self.ledger_switched = False   # 窓で切り替え、古いものを後片付けに残した
        self.last_office_progress_done = None
        self.last_es_progress_done = None

    def partial_stage_snapshot(self) -> dict:
        stage_state = self.stage_state
        counts = summaries._counts_summary(
            stage_state["drep"], stage_state["es_summary"], stage_state["manifest"],
            stage_state["rows"], scan_passes=1,
            graph_nodes=stage_state["nodes"], graph_edges=stage_state["edges"])
        return {"counts": counts} if counts else {}

    def close_stage_timing(self) -> None:
        stage_writer = self.stage_writer
        stage_timings = self.stage_timings
        stage = stage_writer._current
        if stage is None or stage_timings.get(stage, {}).get("finished_at") is not None:
            return
        stage_writer.finish()
        try:
            measured = resource_meter.stage_summary(stage)     # 待ちの理由ごとの時間とメモリの標本
            stage_timings[stage].update(measured)
            resource_meter.log_summary(stage_progress.STAGE_LABELS.get(stage, stage), stage_timings[stage]["elapsed_ms"], measured)
        except Exception:
            _log.debug("段の計測の記録に失敗しました（取り込み自体は継続）: stage=%s", stage, exc_info=True)

    def progress(self, stage, done=None, total=None):
        if stage != self.stage_writer._current:
            self.close_stage_timing()
            self.stage_writer.start(stage)
            resource_meter.set_stage(stage)
        self.run_progress.set_stage(stage, done, total)

    def office_progress(self, done, total):
        # `_PROGRESS_FILE_INTERVAL` 件ごとに間引く（先頭・末尾は必ず書く）
        last = self.last_office_progress_done
        if done in (0, total) or last is None or done - last >= stage_progress._PROGRESS_FILE_INTERVAL:
            self.last_office_progress_done = done
            self.progress("office_md", done=done, total=total)

    def es_progress(self, done, total):
        last = self.last_es_progress_done
        if last == done:
            return
        if done in (0, total) or last is None or done - last >= stage_progress._PROGRESS_FILE_INTERVAL:
            self.last_es_progress_done = done
            self.progress("es_index", done=done, total=total)

    def record(self, status, reflected=None, ledger=0, extra_flags=(), drep=None,
               es_summary=None, neo4j_summary=None,
               confirm_sig=None, confirm_manifest=None, confirm_doc_count=None,
               confirm_scan_report=None, confirm_publication=None, interrupted=False, stop=None):
        world, run_id, op = self.world, self.run_id, self.op
        stop = stop or {}
        fl = list(stop.get("flags", [])) + list(self.flags) + list(extra_flags)   # 止めた理由は切り詰めの外に落とさない
        snap = {"docs": len(self.rows), "nodes": len(self.nodes), "edges": len(self.edges), "flags": fl}
        if interrupted:
            snap["interrupted"] = True       # 停止要求で区切りに止まった（起動時に自動で続きを始める）。起動時の格下げと同じ表し方
            snap["op"] = op
            if stop.get("stop_reason"):
                snap["stop_reason"] = stop["stop_reason"]   # 空きの不足で止まった（起動時に自動では再開しない）
        if drep is not None:
            # office_md 段の要約（失敗した run でも、derive まで進んでいれば失敗ファイル一覧を残す）
            snap["office_md"] = summaries._office_md_stage_summary(drep)
            snap["failed_files"] = failed_list._failed_files_summary(drep, self.manifest)
            snap["partial_extraction_suspected"] = summaries._partial_extraction_summary(drep)
        if es_summary is not None:
            snap["es"] = es_summary
        if neo4j_summary is not None:
            snap["neo4j"] = neo4j_summary
        if status == "failed" and not interrupted:
            summaries._log_run_failure(world, run_id, fl)
        # 失敗の一覧は、グラフ・ES・台帳の反映まで成功した run の確定（署名の確定と同じトランザクション）でだけ置き換える
        failed_docs = (_failed_doc_reasons(drep)
                       if confirm_sig is not None and drep is not None and "rag_failures" in drep else None)
        # run 終端で今開いている段を閉じてから記録する
        self.close_stage_timing()
        if self.stage_timings:
            snap["stage_timings"] = {k: dict(v) for k, v in self.stage_timings.items()}
        measured_run = resource_meter.snapshot()
        if measured_run:
            snap["resource"] = measured_run
            resource_meter.log_summary(f"取り込み全体（資料フォルダ {world}）", None, measured_run)
        counts = summaries._counts_summary(drep, es_summary, self.manifest, self.rows if self.rows_known else None,
                                 scan_rep=confirm_scan_report, scan_passes=1,
                                 graph_nodes=len(self.nodes), graph_edges=len(self.edges))
        if counts:
            snap["counts"] = counts
        pending = {"status": status, "extraction_snapshot": snap, "published_snapshot": reflected,
                  "source_doc_ids": [r["name"] for r in self.rows], "confirm_sig": confirm_sig,
                  "confirm_manifest": confirm_manifest, "confirm_doc_count": confirm_doc_count,
                  "confirm_scan_report": confirm_scan_report, "confirm_resolve_sig": self.applied_resolve_sig,
                  "failed_docs": failed_docs}
        if not self.finalize:
            # `finalize=False`: この行の DB 確定は呼び出し元に委ねる
            return {"world": world, "status": status, "ledger": ledger,
                    "nodes": len(self.nodes), "edges": len(self.edges), "flags": fl, "run": None,
                    "_pending_finalize": pending}
        # 開始時に確保済みの行（`run_id`）を完了状態へ UPDATE する。`confirm_sig` があるとき（成功確定パス）だけ、
        # run 完了と world 側の署名/manifest/doc_count/scan_report の確定を同一トランザクションで行う（重い計算は呼び出し前に済ませる）
        if confirm_sig is not None:
            rec = store.finish_ingest_run_and_confirm_world(
                run_id, world, status=status, extraction_snapshot=snap,
                published_snapshot=reflected, source_doc_ids=pending["source_doc_ids"],
                sig=confirm_sig, manifest=confirm_manifest, doc_count=confirm_doc_count,
                scan_report=confirm_scan_report, resolve_sig=self.applied_resolve_sig,
                drop=replace_guard.final_check(self.replace_row),
                **({"publication": confirm_publication} if confirm_publication is not None else {}),
                **({"failed_docs": failed_docs} if failed_docs is not None else {}))
            if failed_docs is not None:
                failed_list._write_failed_docs_marker(world)
        else:
            rec = replace_guard.finish_run(world, run_id, status=status, nothing_swapped=True, unpublished=not self.window_open,
                                           extraction_snapshot=snap, published_snapshot=reflected,
                                           source_doc_ids=pending["source_doc_ids"])
        # terminal 化のこの1点から Webhook 通知を best-effort で発火する（取り込みの成否には影響させない）。停止による中断は失敗ではないので送らない
        if not interrupted:
            try:
                webhooks.notify_run_terminal(world, run_id, op, status, doc_count=len(self.rows))
            except Exception:
                _log.warning("Webhook 通知の起動に失敗しました（取り込み自体は継続）: world=%s", world,
                            exc_info=True)
        return {"world": world, "status": status, "ledger": ledger,
                "nodes": len(self.nodes), "edges": len(self.edges), "flags": fl, "run": rec,
                **({"interrupted": True} if interrupted else {})}

    def pg_replace_failed(self, e, n, m, neo4j_duration_sec):
        # 台帳の下書き・切り替えの失敗を記録して再送出する。last_sig は前回の署名のまま（下書き）か窓で無効化済み（切り替え）＝次回 sync が作り直して自己修復する
        world, run_id, op = self.world, self.run_id, self.op
        rows, nodes, edges, drep = self.rows, self.nodes, self.edges, self.drep
        self.close_stage_timing()   # pg_replace 段の時刻をここで確定する
        measured_run = resource_meter.snapshot()
        summaries._log_run_failure(world, run_id, [{"doc": None, "action": "blocked", "reason": f"pg_replace_failed:{e.__class__.__name__}"}])
        pending = {"status": "failed", "source_doc_ids": [r["name"] for r in rows],
                  "extraction_snapshot": {"docs": len(rows), "nodes": len(nodes), "edges": len(edges),
                                          "flags": list(self.flags), "degraded": True,
                                          "stage": "pg_replace", "error": e.__class__.__name__,
                                          "office_md": summaries._office_md_stage_summary(drep),
                                          "failed_files": failed_list._failed_files_summary(drep, self.manifest),
                                          "partial_extraction_suspected":
                                              summaries._partial_extraction_summary(drep),
                                          "neo4j": {"nodes": n, "edges": m,
                                                   "duration_sec": round(neo4j_duration_sec, 3)},
                                          "stage_timings": {k: dict(v) for k, v in self.stage_timings.items()},
                                          **({"resource": measured_run} if measured_run else {}),
                                          "counts": summaries._counts_summary(
                                              drep, None, self.manifest, rows if self.rows_known else None,
                                              scan_passes=1, graph_nodes=len(nodes), graph_edges=len(edges))},
                  "published_snapshot": {"nodes": n, "edges": m},
                  "confirm_sig": None, "confirm_manifest": None, "confirm_doc_count": None,
                  "confirm_scan_report": None}
        if self.finalize:
            try:
                store.finish_ingest_run(
                    run_id, status=pending["status"], source_doc_ids=pending["source_doc_ids"],
                    extraction_snapshot=pending["extraction_snapshot"],
                    published_snapshot=pending["published_snapshot"])
                e._sherpa_ingest_run_recorded = True   # 呼び出し元（_run_worker_or_503 等）の二重記録を防ぐ
                try:
                    webhooks.notify_run_terminal(world, run_id, op, pending["status"])
                except Exception:
                    _log.warning("Webhook 通知の起動に失敗しました: world=%s", world, exc_info=True)
            except Exception as record_exc:
                _log.warning(
                    "pg_replace 失敗の記録に失敗（best-effort・元の例外はそのまま re-raise）: %s", record_exc)
        else:
            # `finalize=False`: ここでは書かず、保留分を例外に添えて呼び出し元へ伝える
            e._sherpa_ingest_run_pending = pending
        raise e
