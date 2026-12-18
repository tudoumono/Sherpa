"""派生物の作り直しで、1 ファイルの Evidence IR と RAG 表現を書く。"""
from __future__ import annotations

from pathlib import Path

from ... import json_io
from ..office_observation import _merge_provenance_metadata
from . import base, build_run, evidence_build, refresh


def _generate_evidence(
    run: build_run._BuildRun,
    rp: Path,
    rel: str,
    *,
    extraction_path: Path | None = None,
    legacy_ir=None,
    consume_legacy: bool = False,
    legacy_conversion: dict | None = None,
    prebuilt_evidence=None,
    precomputed_evidence=None,
    prerendered=None,
    precomputed_error: BaseException | None = None,
) -> str | None:
    """1 ファイルの Evidence IR と RAG 表現（rag.md・rag_chunks・context）を書き、rag.md の本文を返す（書けなければ None）。"""
    actual = extraction_path or rp
    display_report: dict = {}
    written, extracted_evidence = _write_evidence_ir(
        run, rp, rel, actual, display_report, legacy_ir=legacy_ir, consume_legacy=consume_legacy,
        legacy_conversion=legacy_conversion, prebuilt_evidence=prebuilt_evidence,
        precomputed_evidence=precomputed_evidence, prerendered=prerendered, precomputed_error=precomputed_error)
    if not written:
        return None
    if display_report.get("enabled"):
        run.office_display_requested += int(display_report.get("requested_cells") or 0)
        run.office_display_applied += int(display_report.get("applied_cells") or 0)
        if display_report.get("status") == "fallback_linux":
            run.office_display_fallback_docs += 1
        profile = display_report.get("worker_profile")
        if isinstance(profile, dict) and isinstance(profile.get("profile_hash"), str):
            run.office_display_profiles[profile["profile_hash"]] = profile
        _merge_provenance_metadata(run.dr / (rel + ".md"), {"office_display": display_report})
    return _write_rag(run, rp, rel, actual, extracted_evidence, prebuilt_evidence=prebuilt_evidence, prerendered=prerendered)


def _write_evidence_ir(
    run: build_run._BuildRun, rp: Path, rel: str, actual: Path, display_report: dict, *,
    legacy_ir, consume_legacy: bool, legacy_conversion: dict | None, prebuilt_evidence,
    precomputed_evidence, prerendered, precomputed_error: BaseException | None,
) -> tuple[bool, object]:
    """Evidence IR を書く。返値は（書けたか, 抽出した Evidence）。抽出に失敗したら失敗の知らせの Evidence へ縮退する。"""
    from .. import evidence_ir
    try:
        if prerendered is not None:          # 先読みの子が描画まで済ませた＝中身をそのまま書く
            extracted_evidence = None
            json_io.write_bytes_atomic(run.dr_ir / (rel + ".evidence.json"), prerendered.evidence_gz, durable=True)
        else:
            if precomputed_error is not None:    # 先に行った抽出の失敗＝抽出し直さずに同じ例外として扱う
                raise precomputed_error
            extracted_evidence = prebuilt_evidence or evidence_build._extract_canonical_evidence(
                rp, extraction_path=actual, legacy_ir=legacy_ir, consume_legacy=consume_legacy,
                legacy_conversion=legacy_conversion, office_display_report=display_report,
                precomputed=precomputed_evidence)
            evidence_ir.write_json_atomic(run.dr_ir / (rel + ".evidence.json"), extracted_evidence)
        run.evidence_ir_generated += 1
    except OSError:
        run.evidence_ir_failed += 1
        run.evidence_ir_failures.append({"doc": rel, "reason": "write_failed"})
        base._log.warning(
            "evidence.json の書込に失敗しました（次回 sync で再試行）: %s", rel)
        return False, None
    except Exception as e:
        base._log.warning(
            "Evidence IR生成に失敗したためsource-level failed noticeへ縮退します: %s", rel, exc_info=True)
        try:
            extracted_evidence = evidence_build._build_source_failure_evidence(
                rp, detail={"error_class": e.__class__.__name__})
            evidence_ir.write_json_atomic(run.dr_ir / (rel + ".evidence.json"), extracted_evidence)
            run.evidence_ir_generated += 1
            run.source_failure_notices.add(rel)
        except Exception as fallback_error:
            run.evidence_ir_failed += 1
            run.evidence_ir_failures.append({
                "doc": rel,
                "reason": f"fallback_failed:{fallback_error.__class__.__name__}",
            })
            base._log.warning(
                "source-level failed Evidenceの生成にも失敗しました: %s", rel, exc_info=True)
            return False, None
    return True, extracted_evidence


def _write_rag(
    run: build_run._BuildRun, rp: Path, rel: str, actual: Path, extracted_evidence, *,
    prebuilt_evidence, prerendered,
) -> str | None:
    """RAG 表現（rag.md・rag_chunks・context）を書き、rag.md の本文を返す。描画に失敗したら失敗の知らせへ縮退する。"""
    from ..doc_context import storage
    from ..rag_render import api
    try:
        assets_dir = run.dr_rag / (rel + ".assets")
        observation_set = None
        figure_texts = None
        figure_drops: dict = {}
        if prerendered is not None or prebuilt_evidence is None or actual.suffix.lower() not in base.LEGACY_OFFICE_EXT:
            if prerendered is not None:
                figure_drops = prerendered.figure_drops
            else:
                evidence_build._extract_evidence_assets(rp, actual, extracted_evidence, assets_dir, rel)
                observation_set, figure_texts = evidence_build.build_observation_inputs(
                    extracted_evidence, rel, assets_dir, figure_drops)
            run.pending_meta.clear()
            run.observation_failures.extend(
                {"doc": rel, "reason": r} for r in refresh.record_figure_notes(run.dr, rel, run.pending_meta, figure_drops))
        if prerendered is not None:
            markdown = prerendered.markdown
            json_io.write_text_atomic(run.dr_rag / (rel + ".rag.md"), evidence_build._stamp_rule_only_rag_markdown(markdown))
            json_io.write_bytes_atomic(run.dr_rag / (rel + ".rag_chunks.jsonl"), prerendered.chunks_gz, durable=True)
            json_io.write_bytes_atomic(run.dr_ir / (rel + ".context.json"), prerendered.context_gz)
        else:
            rendered = api.render(
                extracted_evidence, source_name=rel, observation_set=observation_set,
                figure_texts=figure_texts)
            markdown = rendered.markdown
            json_io.write_text_atomic(
                run.dr_rag / (rel + ".rag.md"), evidence_build._stamp_rule_only_rag_markdown(markdown))
            api.write_chunks_atomic(run.dr_rag / (rel + ".rag_chunks.jsonl"), rendered.chunks)
            storage.write_json_atomic(run.dr_ir / (rel + ".context.json"), rendered.context, extracted_evidence)
        run.rag_generated += 1
        return markdown
    except OSError:
        run.rag_failed += 1
        run.rag_failures.append({"doc": rel, "reason": "write_failed"})
        base._log.warning(
            "pipe-free RAG表現の書込に失敗しました（次回 sync で再試行）: %s", rel)
        return None
    except Exception as e:
        # Evidence 抽出は成功しても renderer の coverage 検証だけが文書固有の構造で失敗することがある。
        # その 1 件を generation 全体の失敗にせず、原本 identity に拘束した source-level failed notice へ置き換える。
        # notice 自体の render に失敗した場合だけ rag_failed として公開を止める。
        if prebuilt_evidence is not None or rel in run.source_failure_notices:
            run.rag_failed += 1
            run.rag_failures.append({"doc": rel, "reason": f"render_failed:{e.__class__.__name__}"})
            base._log.warning(
                "pipe-free RAG noticeの生成に失敗しました: %s", rel, exc_info=True)
            return None
        base._log.warning(
            "pipe-free RAG表現の生成に失敗したためsource-level failed noticeへ縮退します: %s",
            rel,
            exc_info=True,
        )
        return _write_rag_failure_notice(run, rp, rel, e)


def _write_rag_failure_notice(run: build_run._BuildRun, rp: Path, rel: str, e: Exception) -> str | None:
    """描画に失敗した文書を、失敗の知らせの Evidence と RAG 表現に置き換えて書き、rag.md の本文を返す（書けなければ None）。"""
    from .. import evidence_ir
    from ..rag_render import api
    try:
        failed_evidence = evidence_build._build_source_failure_evidence(
            rp, detail={"error_class": e.__class__.__name__})
        evidence_ir.write_json_atomic(run.dr_ir / (rel + ".evidence.json"), failed_evidence)
        rendered = api.render(failed_evidence, source_name=rel)
        json_io.write_text_atomic(
            run.dr_rag / (rel + ".rag.md"), evidence_build._stamp_rule_only_rag_markdown(rendered.markdown))
        api.write_chunks_atomic(run.dr_rag / (rel + ".rag_chunks.jsonl"), rendered.chunks)
        run.source_failure_notices.add(rel)
        run.rag_generated += 1
        return rendered.markdown
    except OSError:
        run.rag_failed += 1
        run.rag_failures.append({"doc": rel, "reason": "fallback_write_failed"})
        base._log.warning(
            "source-level failed RAG noticeの書込に失敗しました: %s", rel, exc_info=True)
        return None
    except Exception as fallback_error:
        run.rag_failed += 1
        run.rag_failures.append({
            "doc": rel,
            "reason": f"fallback_render_failed:{fallback_error.__class__.__name__}",
        })
        base._log.warning(
            "source-level failed RAG noticeの生成にも失敗しました: %s", rel, exc_info=True)
        return None
