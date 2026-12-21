"""変更検知つきの取り込み（変わったときだけ作り直す）と、派生だけの軽い作り直し。"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone

from ... import scope_infer, store, text_encoding, worlds
from .. import background, human_md_refresh, replace_guard, resolve_settings, substage; from ..derived import refresh, ocr_routes, sigs, arms_state
from ...publication import binding
from ...store.replace_rows import ReplaceRow
from .. import es_reflect
from . import stage_progress, es_step, graph_reflect, ocr_catchup, full_run, unchanged_sync

# MD 変換（取り込み進行ログ）は専用ログ（sherpa.ingest.convert）へまとめる（`sherpa/log_setup.py`・`derived/base.py` と同じ系統）
_log = logging.getLogger("sherpa.ingest.convert")


def _derived_stale(world) -> bool:
    """派生 MD の作り直しが要るか（変更検知の無変化判定に併用）。

    派生ディレクトリが無いのに変換可能な Office があれば True。アーム構成（有効アーム＋PDF バックエンド）が変わったときも True。
    一度ビルドすればディレクトリは残るので無限ループしない。
    """
    dmd = worlds.derived_md_dir(world)
    if dmd.exists():
        return arms_state.arms_sig_drift(dmd)             # アーム構成/PDF バックエンドの変化で作り直す
    wd = worlds.world_dir(world)
    if not wd:
        return False
    return any(rp.suffix.lower() in arms_state.convertible_exts() for rp, _ in scope_infer.safe_files(wd))


def _refresh_derived_representations(world, sig, *, run_id=None, row: ReplaceRow) -> tuple[str | None, dict | None, str | None]:
    """`sync()` の軽量再生成分岐（human_md/document_ir/evidence/rag の drift のみで、arms drift・force・原本変化は無い）。

    呼び出し元は `store.world_lock` の中で呼ぶ（derived への書込を並行の `run()`/`sync()` と競合させない）。
    戻り値は `(status, es_refresh_info, failure_reason)`。
    - `status`: sidecar 欠落を検知したら `"needs_full_run"`（呼び出し元が同じ lock 区間で `_run_locked()` を直接呼ぶ）。
      drift が無ければ `None`。軽量再生成を実行したら `"handled"`（全て成功）か `"rag_failed"`（`failure_reason` に詳細）。
    - `es_refresh_info`: ここで ES 再索引を実行したときだけ `{"summary", "stage_timing"}`（呼び出し元の明示 ES 自己修復と同形）。呼び出し元が `counts`/`stage_timings` へ畳み込む。
    呼び出し元は `"handled"` でも backfill/ES 自己修復をスキップしない（human_md が書き換える `{rel}.md` は legacy 縮退で ES の索引元になりうる）。

    手順:
    ① sidecar（`.md`/`.md.meta.json`/`.evidence.json`）の欠落確認を、drift の有無に関わらず必ず先に行い、欠落なら全再構築へ回す。
    ② human_md drift → `refresh_human_md`（`{rel}.md` だけの軽量再生成）。他の drift とは独立に必ず個別に確認・実行する。
    ③ document_ir drift → `refresh_document_ir`（全 OOXML 文書を対象に再生成）。続けて ④ evidence→rag→（RAG_ES 有効時は）ES 反映まで連鎖させる。
    ⑤ ③を経ない場合の evidence drift → `refresh_evidence_ir`（evidence→rag も）。⑥ ③⑤を経ない場合の rag drift → `refresh_rag`。

    守ること:
    - document_ir を再生成したら、evidence/rag の drift 判定によらず必ず連鎖再生成する。
    - `refresh_document_ir` が1文書失敗しても連鎖は止めない（`error` キー＝構造的な setup 失敗のときだけ止める）。
      `.document_ir_sig` は資料フォルダ単位で1つなので、失敗が残る限り次回も全件を再実行する。
    - `.document_ir_sig` は `write_document_ir_sig_marker=False` で呼び、連鎖した evidence/rag（と ES 反映）の成功を確認してから
      `write_document_ir_sig_marker()` で確定する（先に確定すると再試行の入口が失われる）。
    """
    wd = worlds.world_dir(world)
    dmd = worlds.derived_md_dir(world)
    if not wd or not dmd.exists():                      # text/code のみの資料フォルダは評価対象が無い
        return None, None, None
    if refresh.rag_sidecars_missing(wd, dmd, world=world):   # ① drift の有無によらず常に確認する
        return "needs_full_run", None, None
    human_md_handled, human_md_failure_reason = human_md_refresh.refresh_human_md_drift(wd, dmd, world, row=row)   # ② 他の drift と独立・失敗しても以降は続行
    if ocr_routes.ocr_route_refresh_needed(dmd):
        ocr_catchup._refresh_ocr_routes(world, dmd, row=row)
        human_md_handled = True
    document_ir_drift = sigs.document_ir_sig_drift(dmd)
    evidence_drift = sigs.evidence_ir_sig_drift(dmd)
    rag_drift = sigs.rag_sig_drift(dmd)
    if not document_ir_drift and not evidence_drift and not rag_drift:
        if human_md_failure_reason:
            return "rag_failed", None, human_md_failure_reason
        return ("handled" if human_md_handled else None), None, None
    document_ir_ok = True                                # document_ir を経由しない経路では真のまま
    if document_ir_drift:
        failed, document_ir_ok, human_md_failure_reason = _refresh_document_ir_step(
            world, wd, dmd, row, human_md_failure_reason)
        if failed is not None:
            return failed
    failed = _refresh_evidence_rag_step(world, wd, dmd, row, document_ir_drift or evidence_drift, human_md_failure_reason)
    if failed is not None:
        return failed
    return _reindex_and_confirm(world, sig, run_id, dmd, row, document_ir_drift and document_ir_ok, human_md_failure_reason)


def _refresh_document_ir_step(world, wd, dmd, row, human_md_failure_reason):
    """③ document_ir の軽量再生成。戻り値は `(ここで終える 3 つ組 または None, document_ir_ok, human_md_failure_reason)`。"""
    document_ir_ok = True
    doc_result = refresh.refresh_document_ir(wd, dmd, row=row, write_document_ir_sig_marker=False, world=world)
    if doc_result.get("error"):                      # 構造的な setup 失敗＝1文書も処理できていない
        _log.warning(
            "document_ir の軽量再生成に失敗しました（次回 sync で再試行）: world=%s detail=%s",
            world, doc_result)
        reason = f"document_ir_refresh_failed:{doc_result.get('error')}"
        if human_md_failure_reason:
            reason = f"{human_md_failure_reason};{reason}"
        return ("rag_failed", None, reason), document_ir_ok, human_md_failure_reason
    if doc_result.get("document_ir_failed", 0):
        document_ir_ok = False                       # マーカーは未確定のまま・今回の evidence/rag 連鎖は継続する
        _partial = f"document_ir_refresh_failed:{doc_result.get('document_ir_failed')}"
        human_md_failure_reason = (f"{human_md_failure_reason};{_partial}"
                                   if human_md_failure_reason else _partial)   # 部分失敗も run の終端へ引き継ぐ
        _log.warning(
            "document_ir の軽量再生成で一部の文書が失敗しました（マーカーは world 単位のため"
            "全 OOXML 文書を対象に次回 sync も再実行されます・今回分の evidence/rag への"
            "連鎖は継続します）: world=%s detail=%s", world, doc_result)
    return None, document_ir_ok, human_md_failure_reason


def _refresh_evidence_rag_step(world, wd, dmd, row, evidence_chain, human_md_failure_reason):
    """④⑤⑥ evidence→rag（document_ir か evidence が drift のとき）または rag だけを再生成する。失敗なら終える 3 つ組を返す。"""
    if evidence_chain:
        result = refresh.refresh_evidence_ir(wd, dmd, row=row, write_rag_sig_marker=False, world=world)
        ok = not result.get("error") and result.get("evidence_ir_failed", 0) == 0 \
            and result.get("rag_failed", 0) == 0
    else:
        result = refresh.refresh_rag(wd, dmd, row=row, write_rag_sig_marker=False, world=world)
        ok = not result.get("error") and result.get("rag_failed", 0) == 0
    if not ok:
        _log.warning(
            "RAG/Evidence IR の軽量再生成に失敗しました（次回 sync で再試行）: world=%s detail=%s",
            world, result)
        reason = f"rag_refresh_failed:{result.get('error') or result.get('rag_failed')}"
        if human_md_failure_reason:
            reason = f"{human_md_failure_reason};{reason}"
        return "rag_failed", None, reason
    return None


def _reindex_and_confirm(world, sig, run_id, dmd, row, confirm_document_ir, human_md_failure_reason):
    """グラフを追いつかせ、ES を張り直して、各マーカーを確定する。`confirm_document_ir` は document_ir が drift かつ全件成功だったとき真。"""
    # rag.md が書き換わったので、ES 反映の成否に関わらずグラフ（言及エッジ）を追いつかせる（`store.world_lock` 保持中の呼び出し元から lock-free ヘルパーを呼ぶ）
    graph_reflect._reflect_graph_after_rag_rewrite(world, row=row)
    # human_md は RAG_ES の設定に関わらず ES の索引内容に影響しうるため、共通ヘルパが `.human_md_es_sig` の無効化/確定/失敗記録まで面倒を見る
    _es_t0 = time.monotonic()
    _es_started_at = datetime.now(timezone.utc).isoformat()
    esr = es_step.index_world_with_human_md_holdback(world, content_sig=sig, run_id=run_id, row=row)
    _es_finished_at = datetime.now(timezone.utc).isoformat()
    es_ok = esr.get("available") is True and not esr.get("error")
    # 呼び出し元の明示 ES 自己修復と同形（呼び出し元が `counts`/`stage_timings` へ畳み込む）
    es_refresh_info = {
        "summary": es_step._es_summary(esr),
        "stage_timing": {
            "started_at": _es_started_at,
            "finished_at": _es_finished_at,
            "elapsed_ms": round((time.monotonic() - _es_t0) * 1000),
        },
    }
    if es_ok:
        sigs.write_rag_sig_marker(dmd)
    else:
        _log.warning(
            "RAG refresh後のES再索引が失敗しました（次回 sync で再試行）: world=%s", world)
    # document_ir マーカーは、document_ir 自体が全件成功し、連鎖した evidence/rag（と該当すれば ES 反映）も成功してから確定する
    if confirm_document_ir and es_ok:
        sigs.write_document_ir_sig_marker(dmd)
    human_md_failure_reason = es_reflect.with_marker_failure(human_md_failure_reason, esr)
    if human_md_failure_reason:                          # evidence/rag/ES は成功したが human_md/document_ir の一部が残った
        return "rag_failed", es_refresh_info, human_md_failure_reason
    return "handled", es_refresh_info, None


def sync(world, *, reflect=True, force=False, run_id=None, on_run_id=None, op: str = "sync") -> dict:
    """`_sync_impl` の薄いラッパー。成功後に rag.md の LLM 成形を後追いの対象に登録する（`llm_render.request_followup`・実行は取り込みワーカーが run の後に行う）。

    資料フォルダが解決できなかった（`status="unavailable"`）場合と、`SHERPA_TEST_DB_ISOLATED`（pytest 実行中に立つ内部フラグ）が立っている間は登録しない。
    登録の失敗は best-effort で、`sync()` の戻り値・例外には影響させない。
    """
    from ...publication import updates

    def apply_changes():
        with resolve_settings.pinned(world), replace_guard.settings_pinned(), scope_infer.walk_reuse_scope():
            return _sync_impl(world, reflect=reflect, force=force, run_id=run_id, on_run_id=on_run_id, op=op)

    writer_mark = stage_progress._stage_writer_mark()
    try:
        result = updates.run(world, "rerun" if force else op, apply_changes)
    except background.StopRequested as e:           # 変更なしの分岐の ES の区切りで止まった＝失敗ではなく中断（起動時に自動で続きを始める。空きの不足は除く）
        _log.info("ES 索引の区切りで同期を中断しました: world=%s・%s", world, str(e) or "停止要求")
        if run_id is not None:
            try:
                writers = getattr(stage_progress._stage_writers, "items", [])
                partial = writers[-1].payload() if len(writers) > writer_mark else {}
                store.finish_ingest_run(run_id, status="failed", extraction_snapshot={
                    **partial, "changed": False, "interrupted": True, "op": op,
                    **background.stop_record(e)})
            except Exception:
                _log.warning("中断の記録に失敗しました（best-effort）: world=%s run_id=%s", world, run_id, exc_info=True)
        return {"world": world, "changed": False, "status": "failed", "ledger": 0, "interrupted": True}
    finally:
        substage.unbind()
        stage_progress._close_stage_writers(writer_mark)
    if (result.get("status") != "unavailable" and not os.environ.get("SHERPA_TEST_DB_ISOLATED")
            and not background.stop_requested()):
        try:
            from .. import llm_render
            llm_render.request_followup(world)
        except Exception:
            _log.warning(
                "LLM 成形の後追い登録に失敗しました（次回 sync で再試行）: world=%s", world, exc_info=True)
    return result


def _full_run_for_missing_sidecar(world, reflect, run_id, on_run_id, op, scan_kw) -> dict:
    """軽量再生成が sidecar の欠落を見つけたとき、同じ lock 区間で全再構築して結果を返す。"""
    # 欠落検知→全再構築→`.rag_sig` 削除を同一 lock 区間で行う。`run()` は非再入 lock を取り直すので、lock-free 版の `_run_locked` を直接呼ぶ
    res = full_run._run_locked(world, reflect=reflect, created_by="admin",
                      run_id=run_id, on_run_id=on_run_id, op=op, **scan_kw)
    if not sigs.drop_rag_sig_marker(worlds.derived_md_dir(world)):
        _log.warning(
            "sidecar欠落からの全再構築後、`.rag_sig`の削除に失敗しました"
            "（ES再索引の再試行契機を逃す可能性）: world=%s", world)
    return {"world": world, "changed": True, "status": res["status"],
            "ledger": res["ledger"], "flags": list(res.get("flags", []))}


def _sync_impl(world, *, reflect=True, force=False, run_id=None, on_run_id=None,
               op: str = "sync") -> dict:
    """変更検知つき取り込み（「今すぐ更新」・ポーリング・登録時のリラン用）。変わったときだけ再ビルドする。

    署名が前回と同じ（かつ `force=False`）なら no-op（`changed=False`）、違えば `run` する。
    署名不変でも human_md/document_ir/evidence/rag の版だけが drift した場合は `_refresh_derived_representations` の軽量再生成を経由する。
    その後（`"handled"` でもスキップせず）の ES 自己修復（`es.freshness.needs_reindex`→`index_world`）が成功したら `.human_md_es_sig` を確定し、
    部分失敗時は確定せず `store.add_ingest_run(status="failed")` で監査に残す（次回 sync が再試行する）。
    グラフも同じ不変分岐で自己修復する（`world_neo4j.check_graph_counts` が世代/件数の食い違いを検知したら `_reflect_graph_after_rag_rewrite` で作り直す）。
    `reflect=False` では Neo4j に触れないため照合・修復も行わない。

    署名の確定は `_run_locked`（`run` 経由・world_lock 保持中）だけが行う。ここでは `run` 復帰後（lock 解放後）に確定を書き足さない（他プロセスの無効化を復活させるため）。
    `run_id` は呼び出し元が受付時に確保済みの `ingest_runs` 行。`_run_locked` を経由する分岐はそのまま転送し、`_run_locked` に到達しない分岐
    （資料フォルダ未解決／完全な unchanged）は `sync` 自身が最後に `run_id` を terminal 化する（`extracting` のまま残さない）。
    `on_run_id` は `_run_locked` 経由の分岐で run_id が判明したときに呼ばれるコールバック。
    """
    sr = unchanged_sync._SyncRun(world, run_id, op)
    stage_writer = sr.stage_writer

    stage_writer.start("scanning")
    sr.progress("scanning")
    state = full_run.world_state(world, progress=lambda n: sr.progress("scanning", done=n, total=None))
    sig, manifest = state
    scope_infer.reuse_walk(getattr(getattr(state, "scan", None), "walk", None))
    sr.sync_state["manifest"] = manifest
    scan_kw = {"scan": state.scan} if getattr(state, "scan", None) is not None else {}   # 取り込みへ走査結果を渡す
    scan_observation = getattr(state, "scan", None)
    if (scan_observation is not None and scan_observation.started_at
            and scan_observation.finished_at and scan_observation.elapsed_ms is not None):
        stage_writer.replace_completed(
            "scanning", started_at=scan_observation.started_at,
            finished_at=scan_observation.finished_at, elapsed_ms=scan_observation.elapsed_ms)
    if sig is None:
        sr.finalize_if_unused("failed", ["world_unresolved"], stage_timings=sr.stage_timings)
        return {"world": world, "changed": False, "status": "unavailable"}
    row = store.get_world(world)
    prev = row.get("last_sig") if row else None
    replace_row = replace_guard.row_for_run(world, run_id)
    live = binding.current(world) or {}
    if (not force and prev == sig and replace_guard.nothing_pending(replace_row)
            and not live.get("graph_source") and not live.get("graph_pending")
            and not _derived_stale(world) and not text_encoding.needs_redetect((row or {}).get("last_scan_report"))):
        # unchanged 分岐の全て（軽量再生成・バックフィル・グラフ/ES 自己修復・マーカー確定）を単一の `store.world_lock` 区間に収める
        # （区間を分けると並行の sync/rebind/delete が割り込み、反映が参照した派生物と世代が食い違う）。
        # lock は再入できない（別コネクションの自己デッドロック）ので、区間内で `store.world_lock` を取り直さない
        with store.world_lock(world), replace_guard.row_or_scratch(world, replace_row) as unchanged_row:   # derived への書込を同一資料フォルダの並行 run/sync と直列化
            unchanged_row = replace_guard.fix_sources(replace_row, sig, manifest, targets=()) or unchanged_row
            unchanged_sync._seed_failed_list(world, sig, reflect)
            stage_writer.start("refresh_derived")
            refresh_outcome, refresh_es_info, refresh_failure_reason = _refresh_derived_representations(world, sig, run_id=run_id, row=unchanged_row)
            if refresh_outcome == "needs_full_run":
                return _full_run_for_missing_sidecar(world, reflect, run_id, on_run_id, op, scan_kw)
            unchanged_sync._backfill_missing(world, sig, manifest, row)
            graph_repair_failure = unchanged_sync._repair_graph(sr, reflect, unchanged_row)
            es_summary, es_repair_failure, refresh_outcome, refresh_failure_reason = unchanged_sync._repair_es(
                sr, sig, unchanged_row, refresh_outcome, refresh_failure_reason, refresh_es_info)
            return unchanged_sync._finish_unchanged(sr, sig, manifest, es_summary, refresh_outcome, refresh_failure_reason,
                                                    graph_repair_failure, es_repair_failure)
    # `op` を渡して Webhook payload の `op` を呼び出し元の種別にそろえる
    res = full_run.run(world, reflect=reflect, run_id=run_id, on_run_id=on_run_id, op=op, **scan_kw)   # 署名の確定/無効化は run 内部（`_run_locked`）が lock 内で行う
    return {"world": world, "changed": True, "status": res["status"],
            "ledger": res["ledger"], "flags": list(res.get("flags", [])),
            **({"interrupted": True} if res.get("interrupted") else {})}
