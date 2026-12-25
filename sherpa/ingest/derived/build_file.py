"""派生物の作り直しで、1 ファイルを処理する段（入口の上限・キャッシュ・変換・失敗の知らせ・公開）。"""
from __future__ import annotations

import time
from pathlib import Path

from ... import json_io
from .. import background
from ..derived_swap import _proc_rss_gib
from . import base, guards, arms_state, sigs, human_refresh, evidence_build, ocr_routes, conv_cache, plan, refresh, convert, pdf_md
from . import build_run, build_cache, build_notices, build_evidence


def _process_file(run: build_run._BuildRun, rp: Path, rel: str) -> None:
    """1 ファイルを処理する（対象外は飛ばす）。想定外の例外は失敗に数えて止めず、最後にマニフェストを書く。"""
    if run.only is None:
        background.raise_if_stop_requested()   # 停止要求は 1 件ごとの区切りで確かめる（処理中の 1 件は変換キャッシュへ保存するまで進む）
    run.pending_meta.clear()
    ext = rp.suffix.lower()
    if ext not in run.candidate:
        return
    if human_refresh._is_skipped_original(rp, ext):
        # 秘匿名・ロックファイルは拡張子だけの `candidate` 集合では除けないため、変換ループで別途塞ぐ（派生 MD を一切作らない）
        base._log.warning("MD化をスキップします（秘匿名またはノイズのため対象外・ext=%s）", ext)
        return
    background.note_file(rel)
    run.by[ext] += 1
    run.conv_cache_seen_rels.add(rel)        # 剪定用「今回の原本一覧」（成否問わず候補に入った rel すべて）
    # `accepts()`/`convert()` は各アーム実装由来の想定外例外を投げうるため、1 ファイル分の処理をまるごと try/except で包む
    # （1 件の失敗で他ファイルを止めない・failed 計上のみ）
    fs = build_run._FileState(rp=rp, rel=rel, ext=ext)
    _t0 = time.monotonic()
    _rss0 = _proc_rss_gib()
    base._log.info("MD化を開始します: %s%s", rel,
              f"（RSS {_rss0:.1f}G）" if _rss0 is not None else "")
    from ..arms import vision_arm as _vision_arm
    _vlm_calls = _vision_arm.count_calls()   # このファイルの間の VLM の呼び出しの回数（完了行に出す）
    _vlm_tally = _vlm_calls.__enter__()
    try:
        _convert_file(run, fs)
    except OSError as exc:
        base._log.warning(
            "MD化中に想定外のOSErrorが発生しました（failed として継続）: %s", rp, exc_info=True)
        run.failed += 1
        fs.rel_unhandled = True
        # reason はクラス名のみ（str(exc)は原本パス/内容断片を含みうるためUI/DBへは載せない）。
        run.unhandled_failures.append({"doc": rel, "reason": f"unhandled_os_error:{exc.__class__.__name__}"})
    except Exception as exc:
        base._log.warning(
            "MD化中に想定外の例外が発生しました（failed として継続）: %s", rp, exc_info=True)
        run.failed += 1
        fs.rel_unhandled = True
        run.unhandled_failures.append({"doc": rel, "reason": f"unhandled_exception:{exc.__class__.__name__}"})
    finally:
        _vlm_calls.__exit__(None, None, None)   # 区間は先に閉じる（後のマニフェスト処理が例外でも、次のファイルの数に混ざらない）
        if fs.rel_unhandled:
            # 想定外の例外で終わった rel はマニフェスト化しない。公開中に旧い派生物があれば公開の前に付随ファイルの一覧ごと引き継ぐ
            # （旧い本文が残り、手で「再変換」すれば作り直す）。旧い派生物が無ければマニフェスト欠落＝次の更新が要再生成として拾う
            run.unhandled_failed += 1
        elif not refresh._write_derived_sidecar_manifest(run.dr, run.dr_rag, run.dr_ir, rel, human_md_sig=fs.human_md_sig_for_rel):
            # マニフェスト自体の書込失敗も unhandled_failed へ計上し、公開 Gate（build_derived）で止める（不完全な世代を「成功」と偽らない）
            run.unhandled_failed += 1
            run.unhandled_failures.append({"doc": rel, "reason": "manifest_write_failed"})
        _rss1 = _proc_rss_gib()
        _model_note = ("・画像の読み取り " + "・".join(f"{n} 回〔{k}〕" for k, n in sorted(_vlm_tally.items()))
                       if _vlm_tally else "・モデル呼び出しなし")
        base._log.info("MD化が%sしました: %s（%.1f秒%s%s）",
                  "失敗" if fs.rel_unhandled else fs.done_label, rel, time.monotonic() - _t0, _model_note,
                  f"・RSS {_rss0:.1f}G→{_rss1:.1f}G" if _rss0 is not None and _rss1 is not None else "")
        run.processed_candidates += 1
        if run.progress is not None:
            run.progress(run.processed_candidates, run.candidate_total)


def _convert_file(run: build_run._BuildRun, fs: build_run._FileState) -> None:
    """1 ファイルを変換する。途中で結果が決まった段で戻る。"""
    # ① 入口の上限と未対応の知らせ ② キャッシュの照合と復元 ③ 画像単体 ④ 旧形式の先変換 ⑤ アームで変換
    # ⑥ 失敗の知らせ ⑦ 人向け MD・来歴・Document IR の数え・Evidence と rag・キャッシュへの保存
    from ..arms.legacy_convert import convert as legacy_convert_convert
    # 入口ガード群（`size_exceeded`・`cell_count_exceeded`/`uncompressed_size_exceeded`）は per-file キャッシュ照合より先に評価する
    # （逆順だとキャッシュヒットでガードが素通りする）。キャッシュ照合は全ガード通過後にのみ行う。
    verdict, guard_code, guard_detail = _precheck(run, fs)
    if verdict != "ok":
        build_cache._retire_changed_slot_index(run, fs.rp, fs.rel)
    if verdict == "unsupported":                     # PDF(バックエンド無)/旧バイナリ/該当アーム無効は未対応
        _publish_unsupported(run, fs)
        return
    if verdict == "guard":
        _publish_guard_notice(run, fs, guard_code, guard_detail)
        return
    if _restore_from_cache(run, fs):
        return
    # 単体PNG/JPEGはVLM armへ渡さず、OCR非依存のEvidence/RAGを通常成果物として作る。
    if fs.ext in base.RASTER_EVIDENCE_EXT:
        _publish_raster(run, fs)
        return

    fs.conv_path, fs.extra_notes = fs.rp, []
    fs.legacy_conversion = None
    if fs.ext in legacy_convert_convert.LEGACY_EXT_MAP:         # 旧形式＝先に OOXML へ前段変換（LibreOffice 等）
        if not _legacy_preconvert(run, fs):
            return
    _run_arm(run, fs)
    if fs.result is None or fs.result.md is None:
        _publish_conversion_failure(run, fs)
        return
    _publish_converted(run, fs)


def _precheck(run: build_run._BuildRun, fs: build_run._FileState) -> tuple:
    """入口の上限と未対応の判定（先読みの計画が判定済みで原本が変わっていなければ、その判定を使う）。"""
    from .. import md_prefetch
    rp, rel, ext = fs.rp, fs.rel, fs.ext
    planned = run.precheck_memo.pop(rel, None)
    if planned is not None and md_prefetch.source_stat(rp) == planned[0]:
        verdict, guard_code, guard_detail = planned[1]   # 計画で判定済み・原本は変わっていない
        if len(planned) > 2:
            fs.conv_cache_content_hash = planned[2]
    else:
        cached_protection = None            # PDF は鍵の当たったキャッシュが「パスワード付きか」を覚えているので、原本の先頭と末尾を読み直さない
        if ext == ".pdf":
            _key, primary = build_cache._conv_cache_primary_hit(run, rp, rel)
            if primary is not None:
                cached_protection = bool(primary[0].get("password_protected"))
        verdict, guard_code, guard_detail = plan._precheck_target(
            rp, ext, run.conv, password_protected=cached_protection)
    return verdict, guard_code, guard_detail


def _publish_unsupported(run: build_run._BuildRun, fs: build_run._FileState) -> None:
    """未対応の原本を数える（旧形式なら、資料名だけが検索に出る知らせを出す）。"""
    from .. import arms as _arms
    from .. import legacy_provenance
    rp, rel, ext = fs.rp, fs.rel, fs.ext
    if ext in base.LEGACY_OFFICE_EXT:
        unavailable_evidence = legacy_provenance.build_unavailable_evidence(
            rp, status="unsupported", reason_code="legacy_backend_unavailable")
        notice_md = build_evidence._generate_evidence(run, rp, rel, prebuilt_evidence=unavailable_evidence)
        if notice_md is not None:
            dst = run.dr / (rel + ".md")
            dst.parent.mkdir(parents=True, exist_ok=True)
            json_io.write_text_atomic(dst, notice_md)
            notice_result = _arms.ArmResult(
                md=notice_md,
                method="legacy_source_notice",
                confidence=1.0,
                notes=["coverage_status=unsupported", "reason_code=legacy_backend_unavailable"],
            )
            build_notices._write_prov(run, dst, "legacy", notice_result)
            run.published_notice_count += 1
    run.unsupported += 1


def _publish_guard_notice(run: build_run._BuildRun, fs: build_run._FileState, guard_code, guard_detail) -> None:
    """入口の上限で変換前に諦めた原本の知らせを出す（パスワード付きは前回の知らせを使い回す）。"""
    rp, rel = fs.rp, fs.rel
    # 変換前に諦める＝openpyxl/pypdf 等のフルロードを一切発生させない
    if guard_code == "password_protected":
        if build_notices._restore_password_notice(run, rp, rel):
            fs.done_label = "完了（キャッシュ復元）"
            return
        password_rep_before = build_run._conv_cache_rep_snapshot(run)
        build_notices._publish_failed_size_notice(run, rp, rel, guard_code, guard_detail)
        build_notices._store_password_notice(run, rp, rel, password_rep_before)
        return
    build_notices._publish_failed_size_notice(run, rp, rel, guard_code, guard_detail)


def _restore_from_cache(run: build_run._BuildRun, fs: build_run._FileState) -> bool:
    """変換結果キャッシュ（パスの一致・内容の一致）から復元できたら True。外れたら保存の準備だけして False。"""
    rp, rel, ext = fs.rp, fs.rel, fs.ext
    # per-file キャッシュ（`ext in conv` は直前の早期 continue で確定済み）: 原本 mtime/size と変換パイプライン署名が前回成功時と一致すれば、
    # アーム実行・Evidence 生成・LLM/VLM 呼び出しを丸ごとスキップし、キャッシュ済み派生一式をステージングへコピーする。
    # ミスは下の通常経路へ流れる。
    fs.conv_cache_key, hit, content_hit, found_hash, fs.conv_cache_sig_for_rel = build_cache._conv_cache_any_hit(
        run, rp, rel, retire_stale=True)
    fs.conv_cache_content_hash = fs.conv_cache_content_hash or found_hash
    if hit is not None and hit[0].get("legacy_failure"):
        if build_notices._restore_legacy_failure_notice(run, rel, hit):
            fs.done_label = "完了（キャッシュ復元）"
            return True
        hit = None
    if fs.conv_cache_key is not None:
        if hit is not None:
            rep_delta, content_dir = hit
            restore_started = time.monotonic()
            restored = conv_cache._conv_cache_restore(content_dir, rel, run.dr, run.dr_rag, run.dr_ir)
            run.cache_restore_ms += (time.monotonic() - restore_started) * 1000
            if restored:
                build_run._conv_cache_apply_rep_delta(run, rep_delta)
                fs.human_md_sig_for_rel = rep_delta.get("human_md_sig")
                run.converted += 1
                run.cache_restored += 1
                fs.done_label = "完了（キャッシュ復元）"
                return True
        fs.conv_cache_rep_before = build_run._conv_cache_rep_snapshot(run)
        if content_hit is not None:
            rep_delta, content_dir, cached_rel = content_hit
            if conv_cache._conv_cache_restore_content(
                    content_dir, cached_rel, rel, run.dr, run.dr_rag, run.dr_ir):
                rebound = build_run._conv_cache_rebind_rep_delta(rep_delta, cached_rel, rel)
                build_run._conv_cache_apply_rep_delta(run, rebound)
                fs.human_md_sig_for_rel = rebound.get("human_md_sig")
                run.converted += 1
                run.cache_restored += 1
                run.content_cache_restored += 1
                conv_cache._conv_cache_store(
                    run.conv_cache_root, rel, fs.conv_cache_key, rebound, run.dr, run.dr_rag, run.dr_ir,
                    content_hash=fs.conv_cache_content_hash, pipeline_sig=fs.conv_cache_sig_for_rel,
                    source_ext=ext)
                fs.done_label = "完了（内容一致キャッシュ復元）"
                return True
    return False


def _publish_raster(run: build_run._BuildRun, fs: build_run._FileState) -> None:
    """単体の画像（PNG/JPEG）の Evidence・RAG 表現と人向け MD を書く。"""
    from .. import arms as _arms
    rp, rel = fs.rp, fs.rel
    raster_md = build_evidence._generate_evidence(run, rp, rel)
    if raster_md is None:
        run.failed += 1
        run.conversion_failures.append({"doc": rel, "reason": "raster_evidence_failed"})
        return
    result = _arms.ArmResult(
        md=raster_md,
        method="raster_metadata",
        confidence=1.0,
        notes=["image_content=uninterpreted", "ocr_required=false"],
    )
    dst = run.dr / (rel + ".md")
    dst.parent.mkdir(parents=True, exist_ok=True)
    json_io.write_text_atomic(dst, raster_md)
    build_notices._write_prov(run, dst, "raster", result)
    run.converted += 1
    if rel in run.source_failure_notices:            # 失敗の知らせに縮退した結果は一覧に載せる（キャッシュには保存しない）
        run.conversion_failures.append({"doc": rel, "reason": "source_parse_failed"})
    build_cache._conv_cache_store_if_eligible(run, fs)


def _legacy_preconvert(run: build_run._BuildRun, fs: build_run._FileState) -> bool:
    """旧形式を OOXML へ先に変換し、変換後にも入口の上限を当てる。アームでの変換へ進めるなら True。"""
    from .. import legacy_provenance
    from ..arms.legacy_convert import cache
    rp, rel = fs.rp, fs.rel
    prefetch_timed_out = False
    if run.legacy_prefetch is not None:
        run.legacy_prefetch.settle(rel)
        prefetch_timed_out = run.legacy_prefetch.timed_out(rel)   # 先変換が上限まで使って時間切れにしたものは変換し直さない
    legacy_started = time.monotonic()
    materialized = None if prefetch_timed_out else cache.ensure_ooxml(rp, rel, run.legacy_cache)
    run.actual_conversion_ms += (time.monotonic() - legacy_started) * 1000
    if materialized is None:
        _publish_legacy_failure(run, fs, prefetch_timed_out)
        return False
    conv_path, extra_notes = materialized        # 以降は変換済み OOXML を①アームへ渡す
    fs.conv_path, fs.extra_notes = conv_path, extra_notes
    fs.legacy_conversion = legacy_provenance.build(rp, conv_path, extra_notes)
    run.legacy_converted += 1   # 前段変換（旧→新）自体は成功（後続の MD 化成否とは独立に数える）
    # 非圧縮サイズガード: 旧形式変換後の materialized OOXML にも同じ上限を適用する
    uncompressed = guards._office_uncompressed_total_bytes(conv_path)
    if uncompressed is not None and uncompressed > guards._OFFICE_UNCOMPRESSED_CAP_BYTES:
        build_notices._publish_failed_size_notice(
            run, rp, rel, "uncompressed_size_exceeded",
            detail={"measured_bytes": uncompressed, "cap_bytes": guards._OFFICE_UNCOMPRESSED_CAP_BYTES})
        return False
    if conv_path.suffix.lower() == ".xlsx":
        # セル数ガード: 旧形式（.xls→.xlsx）の変換後 xlsx にも、`.xlsx` 原本向けと同じガードを適用する
        materialized_cells = guards._xlsx_estimated_cell_count(conv_path)
        if materialized_cells is None:
            materialized_cells = guards._xlsx_actual_cell_count(conv_path, guards._XLSX_CELL_CAP)
        if materialized_cells is not None and materialized_cells > guards._XLSX_CELL_CAP:
            build_notices._publish_failed_size_notice(
                run, rp, rel, "cell_count_exceeded",
                detail={"measured_cells": materialized_cells, "cap_cells": guards._XLSX_CELL_CAP})
            return False
    return True


def _publish_legacy_failure(run: build_run._BuildRun, fs: build_run._FileState, prefetch_timed_out: bool) -> None:
    """旧形式の先変換ができなかった原本の知らせを出す（失敗なら、原本が変わるまで知らせを使い回せるよう保存する）。"""
    from .. import arms as _arms
    from .. import legacy_provenance
    from ..arms.legacy_convert import convert as legacy_convert_convert, base as legacy_convert_base
    rp, rel, ext = fs.rp, fs.rel, fs.ext
    # `backend_ready=False`（バックエンド未設定/未到達）は失敗ではなく未対応（「失敗」と「対象外」を混ぜない）。
    # `backend_ready=True` で変換を試みて失敗した場合だけ `failed` へ計上し、`take_conversion_failure_reason()` でタイムアウトかどうかを区別する。
    backend_ready = ext in legacy_convert_convert.legacy_exts()
    if backend_ready:
        detail = "timeout" if prefetch_timed_out else legacy_convert_base.take_conversion_failure_reason()
        status, reason = "failed", {
            "timeout": "legacy_conversion_timeout", "memory": "memory_exceeded",
        }.get(detail, "legacy_conversion_failed")
        plan._log_expected_failure(reason, rel)
        legacy_rep_before = build_run._conv_cache_rep_snapshot(run)
    else:
        status, reason = "unsupported", "legacy_backend_unavailable"
    failed_evidence = legacy_provenance.build_unavailable_evidence(
        rp, status=status, reason_code=reason)
    notice_md = build_evidence._generate_evidence(run, rp, rel, prebuilt_evidence=failed_evidence)
    if notice_md is not None:
        dst = run.dr / (rel + ".md")
        dst.parent.mkdir(parents=True, exist_ok=True)
        json_io.write_text_atomic(dst, notice_md)
        notice_result = _arms.ArmResult(
            md=notice_md,
            method="legacy_source_notice",
            confidence=1.0,
            notes=[f"coverage_status={status}", f"reason_code={reason}"],
        )
        build_notices._write_prov(run, dst, "legacy", notice_result)
        run.published_notice_count += 1
    if backend_ready:
        run.failed += 1
        run.legacy_conversion_failures.append({"doc": rel, "reason": reason})
        if notice_md is not None and reason in ("legacy_conversion_timeout", "memory_exceeded", "legacy_conversion_failed"):
            build_notices._store_legacy_failure_notice(run, rp, rel, legacy_rep_before, reason)
    else:
        run.unsupported += 1


def _run_arm(run: build_run._BuildRun, fs: build_run._FileState) -> None:
    """先読みの結果を受け取るか、この場でアームに変換させる（`fs.arm_name`・`fs.result`・`fs.doc_present` を決める）。"""
    rp, rel = fs.rp, fs.rel
    pre = run.prefetch.take(rel, rp) if run.prefetch is not None else None   # 先読み結果（無ければ None＝この場で計算）
    if pre is not None:
        arm_name, result = pre.arm_name, pre.result
        doc_present = pre.has_document
        run.prefetch_child_ms += pre.elapsed_ms
        run.actual_conversion_ms += pre.elapsed_ms
        if result is not None and result.md is not None:
            run.prefetch_converted += 1
    else:
        direct_started = time.monotonic()
        arm_name, result = convert._convert_with_arms(fs.conv_path, run.enabled)  # 最初に受理したアーム 1 本
        run.actual_conversion_ms += (time.monotonic() - direct_started) * 1000
        doc_present = result is not None and result.document is not None
    fs.pre, fs.arm_name, fs.result, fs.doc_present = pre, arm_name, result, doc_present


def _publish_conversion_failure(run: build_run._BuildRun, fs: build_run._FileState) -> None:
    """アームが MD を返さなかった原本を扱う（IR の失敗の知らせ・Evidence だけ残す・スキャン PDF・一般の失敗）。"""
    from ..arms import ooxml_arm
    rp, rel, ext = fs.rp, fs.rel, fs.ext
    arm_name, result, doc_present = fs.arm_name, fs.result, fs.doc_present
    # fail-closed: docx/xlsx は document-ir 構築失敗が直接 md=None を招く（`OoxmlArm.convert()`）。
    # 見逃すと `document_ir_failed` が 0 のまま、版マーカーが「全件成功」として確定してしまう。
    if (result is not None and not doc_present
            and ext in ooxml_arm._IR_EXTS):
        _publish_ir_failure(run, fs)
        return
    if (result is not None and doc_present
            and ext in (".docx", ".xlsx") and arm_name == "ooxml"):
        # IR は構築できたが本文が無く human_md が意図的に None を返した（実質 docx のみ）＝失敗ではない。
        # 今回の版で「空である」と記録し、human_md_sig_drift の無限再評価ループを止める（`.md` は書かない）。
        fs.human_md_sig_for_rel = sigs._current_human_md_sig()
    # 画像だけのXLSXは旧rendererがNoneでもEvidence/RAGを先に残す。
    if ext in base.EVIDENCE_EXT and evidence_build._evidence_arm_selected(ext, arm_name):
        pre = fs.pre                         # 文字の層が無い PDF は、先読みの子が Evidence・描画まで済ませている
        prerendered = pre.rendered if pre is not None else None
        if prerendered is not None:
            run.prefetch.claim(rel)
        notice_md = build_evidence._generate_evidence(
            run, rp, rel, precomputed_evidence=pre.evidence if pre is not None else None, prerendered=prerendered)
        if rel in run.source_failure_notices and notice_md is not None:
            _publish_parse_failure_notice(run, fs, notice_md)
        elif (notice_md is not None and ext == ".pdf" and arm_name == "pdf_text"
              and pdf_md.pdf_text_quality(rp) == "empty" and not pdf_md._pdf_is_encrypted(rp)):
            if _publish_scan_pdf(run, fs):
                return
    if ext == ".pdf":
        fs.human_md_sig_for_rel = sigs._current_pdf_human_md_sig()   # 今の版で評価済みの印（失敗のままでも作り直しを繰り返さない）
    run.failed += 1
    # IR を持たない拡張子（PDF/PPTX 等）の一般失敗も rel・理由を残す。PDF は暗号化を判別可能な範囲で明示する。
    failure = {
        "doc": rel,
        "reason": "password_protected" if (ext == ".pdf" and pdf_md._pdf_is_encrypted(rp)) else "conversion_failed",
    }
    plan._log_expected_failure(failure["reason"], rel)
    fs.done_label = "失敗"
    from ... import corpus_docs   # 遅延 import（循環回避）
    pages = corpus_docs._pdf_pages_summary(result.notes) if result is not None else None
    if pages:                                    # 画像で読んだ PDF が全ページ空・失敗だったときの読めなかったページ数
        failure["pdf_pages"] = pages
    run.conversion_failures.append(failure)


def _publish_ir_failure(run: build_run._BuildRun, fs: build_run._FileState) -> None:
    """Document IR を組めなかった原本を数え、失敗の知らせを出す。"""
    from .. import arms as _arms
    rp, rel, ext = fs.rp, fs.rel, fs.ext
    arm_name, result = fs.arm_name, fs.result
    run.document_ir_failed += 1
    reason = next(
        (n for n in result.notes if n.startswith("document_ir_failed:")),
        "document_ir_failed:unknown")
    run.document_ir_failures.append({"doc": rel, "reason": reason})
    plan._log_expected_failure(
        reason.split(":", 1)[1] if ":" in reason else reason, rel)
    # IR 構築の失敗はここで直接 failed notice を発行する（Evidence 側の独立な再抽出に成否を委ねない）。
    # 委ねると、本文が空の docx などで notice が出ないまま `{rel}.md` が欠落し、文書が台帳・grep から消える。
    if ext in base.EVIDENCE_EXT and evidence_build._evidence_arm_selected(ext, arm_name):
        error_class = reason.split(":", 1)[1] if ":" in reason else reason
        failed_evidence = evidence_build._build_source_failure_evidence(
            rp, detail={"error_class": error_class})
        notice_md = build_evidence._generate_evidence(run, rp, rel, prebuilt_evidence=failed_evidence)
        if notice_md is not None:
            dst = run.dr / (rel + ".md")
            dst.parent.mkdir(parents=True, exist_ok=True)
            json_io.write_text_atomic(dst, notice_md)
            notice_result = _arms.ArmResult(
                md=notice_md,
                method="source_failure_notice",
                confidence=1.0,
                notes=["coverage_status=failed", "reason_code=source_parse_failed"],
            )
            # 変換 arm 名を付けると quality Gate が通常の Document IR chain まで要求するため付けない
            # （変換成功物ではなく、source-level failed coverage を検索可能にする notice）
            build_notices._write_prov(run, dst, "evidence_notice", notice_result)
            run.published_notice_count += 1
    run.failed += 1


def _publish_parse_failure_notice(run: build_run._BuildRun, fs: build_run._FileState, notice_md: str) -> None:
    """Evidence が失敗の知らせに縮退した原本の人向け MD に、その知らせを書く。"""
    from .. import arms as _arms
    rel = fs.rel
    dst = run.dr / (rel + ".md")
    dst.parent.mkdir(parents=True, exist_ok=True)
    json_io.write_text_atomic(dst, notice_md)
    notice_result = _arms.ArmResult(
        md=notice_md,
        method="source_failure_notice",
        confidence=1.0,
        notes=["coverage_status=failed", "reason_code=source_parse_failed"],
    )
    # 変換 arm 名を付けると quality Gate が通常の Document IR chain まで要求するため付けない
    # （変換成功物ではなく、source-level failed coverage を検索可能にする notice）
    build_notices._write_prov(run, dst, "evidence_notice", notice_result)
    run.published_notice_count += 1


def _publish_scan_pdf(run: build_run._BuildRun, fs: build_run._FileState) -> bool:
    """文字の層が無いスキャン PDF に OCR の入力があれば、本文は OCR で検索できる旨の人向け MD を書いて True。"""
    from .. import arms as _arms
    rel = fs.rel
    # 文字の層が無いスキャン PDF: OCR の対象の入力があれば失敗にせず、本文は OCR で検索できる旨の知らせを人向け MD に出す
    ocr_inputs, scan_evidence = ocr_routes._pdf_ocr_route_inputs(run.dr_ir, run.dr_rag, rel)
    if ocr_inputs > 0 and scan_evidence is not None:
        from .. import human_md
        scan_md = human_md.render_pdf_without_text(scan_evidence)
        dst = run.dr / (rel + ".md")
        dst.parent.mkdir(parents=True, exist_ok=True)
        json_io.write_text_atomic(dst, scan_md)
        backend = arms_state._pdf_backend()
        build_notices._write_prov(run, dst, "pdf_text", _arms.ArmResult(
            md=scan_md,
            method="pdf_scan_ocr",
            confidence=1.0,
            notes=([f"backend={backend}"] if backend else [])
            + ["text_layer=none", f"ocr_inputs={ocr_inputs}"],
        ))
        fs.human_md_sig_for_rel = sigs._current_pdf_human_md_sig()
        run.converted += 1
        build_cache._conv_cache_store_if_eligible(run, fs)
        return True
    return False


def _publish_converted(run: build_run._BuildRun, fs: build_run._FileState) -> None:
    """変換できた原本の人向け MD・来歴を書き、Document IR を数え、Evidence と RAG 表現を書いてキャッシュへ保存する。"""
    from ..arms import ooxml_arm
    rp, rel, ext = fs.rp, fs.rel, fs.ext
    pre, arm_name, result, doc_present = fs.pre, fs.arm_name, fs.result, fs.doc_present
    pdf_evidence = None
    pdf_extract_error = None
    if pre is None and ext == ".pdf" and arm_name == "pdf_text":
        # PDF の人向け MD は Evidence から組む（先読みの子は組み済み）。ここで抽出した Evidence はそのまま _generate_evidence へ渡す
        try:
            pdf_evidence = evidence_build._extract_canonical_evidence(rp)
        except Exception as exc:
            pdf_extract_error = exc                  # 抽出の失敗は _generate_evidence が同じ例外として扱う（MD は pdfium 本文のまま）
        if pdf_evidence is not None:
            pdf_md._apply_pdf_human_md(result, pdf_evidence, rp)
    if fs.extra_notes:                                  # 来歴に legacy_backend/soffice バージョンを追記
        result.notes = list(result.notes) + fs.extra_notes
    dst = run.dr / (rel + ".md")                          # 出力名は必ず**原本 rel**（台帳/grep が一致）
    dst.parent.mkdir(parents=True, exist_ok=True)
    json_io.write_text_atomic(dst, result.md)      # 出力MD は委譲変換のまま＝バイト一致（決定的）
    if pre is not None:
        run.partial_extraction_suspected.extend(pre.partial)
    else:
        convert._check_partial_extraction(rp, result.md, rel, result.document, run.partial_extraction_suspected)
    if ext in (".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt") and arm_name == "ooxml":
        fs.human_md_sig_for_rel = sigs._current_human_md_sig()
    elif ext == ".pdf" and arm_name == "pdf_text":
        fs.human_md_sig_for_rel = sigs._current_pdf_human_md_sig()
    build_notices._write_prov(
        run, dst, arm_name, result, legacy_conversion=fs.legacy_conversion)  # 来歴サイドカーをESチャンクメタへ搬送
    # Document IR はメモリ上で Evidence へ移すだけでファイルには書かない（数えるのは原本が素の .docx/.pptx/.xlsx のときだけ）
    if ext in ooxml_arm._IR_EXTS:
        if doc_present:
            if pre is None:
                result.document.doc_id = rel
                result.document.source.path = rel    # 絶対パス（環境依存値）を Evidence に残さない＝決定的
            run.document_ir_generated += 1
        else:
            # アーム側で IR 構築自体が例外で失敗した場合は notes に `document_ir_failed:<ExcClassName>` が残る（md は継続）。IR の失敗も握りつぶさず計上する。
            boom = next((n for n in result.notes if n.startswith("document_ir_failed:")), None)
            if boom is not None:
                run.document_ir_failed += 1
                run.document_ir_failures.append(
                    {"doc": rel, "reason": f"build_failed:{boom.split(':', 1)[1]}"})
    if (ext in base.EVIDENCE_EXT and evidence_build._evidence_arm_selected(ext, arm_name)) or fs.legacy_conversion is not None:
        if not _publish_converted_evidence(run, fs, dst, pdf_evidence, pdf_extract_error):
            return
    run.converted += 1
    build_cache._conv_cache_store_if_eligible(run, fs)


def _publish_converted_evidence(run: build_run._BuildRun, fs: build_run._FileState, dst: Path,
                                pdf_evidence, pdf_extract_error) -> bool:
    """変換できた原本の Evidence と RAG 表現を書く。Evidence が失敗の知らせに縮退したら知らせだけを公開して False。"""
    from .. import arms as _arms
    from ..arms import ooxml_arm
    rp, rel, ext = fs.rp, fs.rel, fs.ext
    pre, result, doc_present = fs.pre, fs.result, fs.doc_present
    # 同じ Document IR を Evidence へ移す
    # （consume_legacy で table cell list を順次空にし、密表で 2 組の cell object を同時保持しない）
    prerendered = pre.rendered if pre is not None else None
    if prerendered is not None:
        run.prefetch.claim(rel)
    evidence_md = build_evidence._generate_evidence(
        run, rp,
        rel,
        extraction_path=fs.conv_path,
        legacy_ir=result.document,
        consume_legacy=result.document is not None,
        legacy_conversion=fs.legacy_conversion,
        precomputed_evidence=pre.evidence if pre is not None else pdf_evidence,
        prerendered=prerendered,
        precomputed_error=pdf_extract_error,
    )
    result.document = None
    if rel in run.source_failure_notices and evidence_md is not None:
        # 通常 MD/Document IR は失敗 notice の検索表現と混在させない。文書単位 failed として notice chain だけを公開し、
        # 他文書は同じ generation で継続する。
        if ext in ooxml_arm._IR_EXTS and doc_present:
            run.document_ir_generated = max(0, run.document_ir_generated - 1)
        fs.human_md_sig_for_rel = None       # .md を失敗noticeで上書き＝human_md版の記録は無効
        json_io.write_text_atomic(dst, evidence_md)
        notice_result = _arms.ArmResult(
            md=evidence_md,
            method="source_failure_notice",
            confidence=1.0,
            notes=["coverage_status=failed", "reason_code=source_parse_failed"],
        )
        build_notices._write_prov(run, dst, "evidence_notice", notice_result)
        run.published_notice_count += 1
        run.failed += 1
        run.conversion_failures.append({"doc": rel, "reason": "source_parse_failed"})
        return False
    return True
