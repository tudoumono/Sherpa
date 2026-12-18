"""Evidence を作る処理と、変換に失敗した原本の知らせ。"""
from __future__ import annotations

from pathlib import Path

from ... import json_io
from ..office_observation import _build_vlm_observation_set, build_observation_inputs  # noqa: F401
from . import base


def _evidence_arm_selected(ext: str, arm_name: str | None) -> bool:
    """原本hashを保ったCanonical Evidenceを生成できる担当armか。"""
    if ext in base.CONVERTIBLE_EXT:
        return arm_name == "ooxml"
    if ext == ".pdf":
        return arm_name in {"pdf_text", "vision"}
    return False


def _extract_canonical_evidence(
    source_path: Path,
    *,
    extraction_path: Path | None = None,
    legacy_ir=None,
    consume_legacy: bool = False,
    legacy_conversion: dict | None = None,
    office_display_report: dict | None = None,
    precomputed=None,
):
    """原本identityと実抽出artifactを分離してCanonical Evidenceを構築する。

    `precomputed`＝先読み（`md_prefetch`）が作った抽出済み Evidence（xlsx は `excel_display` 適用済み）。渡されたら抽出と `excel_display` は行わない。
    """
    from .. import excel_display, evidence as ingest_evidence, legacy_provenance, office_native_display, raster_evidence

    source_path = Path(source_path)
    actual = Path(extraction_path) if extraction_path is not None else source_path
    if source_path.suffix.lower() in base.RASTER_EVIDENCE_EXT:
        extracted = raster_evidence.extract(source_path)
    else:
        if precomputed is not None:
            extracted = precomputed
        else:
            extracted = ingest_evidence.extract(
                actual, legacy_ir=legacy_ir, consume_legacy=consume_legacy)
            if actual.suffix.lower() == ".xlsx":
                excel_display.enrich_evidence(extracted, actual)
        if actual.suffix.lower() == ".xlsx":
            native_report = office_native_display.enrich_evidence(extracted, source_path)
            if office_display_report is not None:
                office_display_report.update(native_report.to_dict())
        if legacy_conversion is not None:
            legacy_provenance.apply_to_evidence(extracted, legacy_conversion)
    return extracted


_ASSET_SKIP_REASONS = {
    "hash_mismatch": "取り出した画像が、読み取り時に控えた画像と一致しません",
    "locator_unresolved": "画像の場所を辿れません",
    "locator_incomplete": "画像の場所の記録が足りません",
    "decode_failed": "画像を変換できません",
}


def _extract_evidence_assets(
    source_path: Path,
    extraction_path: Path,
    extracted,
    destination: Path,
    rel: str | None = None,
) -> list[Path]:
    """素材（画像）を取り出す。PDF で取り出せない・照合が合わない画像は、その 1 枚だけ外して 1 行で知らせ、文書は続ける。"""
    from .. import evidence as ingest_evidence, metafile_text, raster_evidence

    if Path(source_path).suffix.lower() in base.RASTER_EVIDENCE_EXT:
        return raster_evidence.extract_assets(source_path, extracted, destination)
    skipped: list[dict] = []
    written = ingest_evidence.extract_assets(extraction_path, extracted, destination, skipped=skipped)
    for item in skipped:
        base._log.warning("画像を取り出せなかったため、その画像だけ外して続けます（本文は通常どおり）: %s・%s ページ・%s・理由: %s",
                     rel or Path(source_path).name, item.get("page"), item.get("name") or "-",
                     _ASSET_SKIP_REASONS.get(item.get("reason"), item.get("reason")))
    # WMF/EMF の中のビットマップは PNG にして子として並べる（OCR ルートが親の図に結び付けて選ぶ）。
    metafile_text.materialize_children(destination)
    return written


def _render_evidence_for_prefetch(path: Path, rel: str, evidence, assets_dir: Path):
    """先読みの子で動く。① evidence.json の gzip ② 素材の書出し ③ 図の中の文字（VLM なし） ④ 描画と chunks・context.json の直列化。
    ファイルは素材以外書かず、親が書く中身を返す（`_generate_evidence` と同じ順・同じ関数）。
    設計: docs/design/rag.md「人向け MD と RAG 正本の作り分け（マージの実際）」
    """
    from .. import evidence_ir; from ..rag_render import api; from ..doc_context import storage
    from ..md_prefetch import Rendered

    evidence_gz = evidence_ir.to_gzip_bytes(evidence)
    _extract_evidence_assets(path, path, evidence, assets_dir, rel)
    figure_drops: dict = {}
    observation_set, figure_texts = build_observation_inputs(
        evidence, rel, assets_dir, figure_drops, with_vlm=False)
    rendered = api.render(
        evidence, source_name=rel, observation_set=observation_set, figure_texts=figure_texts)
    return Rendered(evidence_gz, rendered.markdown, api.chunks_gzip_bytes(rendered.chunks),
                    figure_drops, str(assets_dir), storage.to_gzip_bytes(rendered.context, evidence))


def _is_source_failure_notice(meta: object) -> bool:
    """full generationが公開したsource-level parse failure noticeか。"""
    if not isinstance(meta, dict) or meta.get("arm") != "evidence_notice":
        return False
    notes = meta.get("notes")
    return isinstance(notes, list) and "reason_code=source_parse_failed" in notes


def failure_notice_reason(meta: object) -> str | None:
    """`{rel}.md.meta.json` が失敗の知らせ（変換に失敗して公開した知らせ。未対応の知らせは含まない）なら、その理由コード（無ければ None）。"""
    if not isinstance(meta, dict) or meta.get("arm") not in ("evidence_notice", "legacy"):
        return None
    if meta.get("method") not in ("source_failure_notice", "legacy_source_notice"):
        return None
    notes = meta.get("notes")
    if not isinstance(notes, list) or "coverage_status=failed" not in notes:
        return None
    for n in notes:
        if isinstance(n, str) and n.startswith("reason_code="):
            return n.split("=", 1)[1] or "source_parse_failed"
    return "source_parse_failed"


def _source_failure_detail(previous_evidence_path: Path) -> dict:
    """旧Evidenceから抽出失敗の診断値だけを引き継ぐ。

    Evidence schema drift時でもnotice自体を再生成できるよう、型付きIRとしては読まずJSONの
    ``error_class``だけを採用する。原本値や推定内容を持ち込まず、診断値が壊れていれば空へ縮退する。
    """
    payload = json_io.read_json(previous_evidence_path, default=None)
    if not isinstance(payload, dict):
        return {}
    coverage = payload.get("coverage")
    if not isinstance(coverage, list):
        return {}
    for item in coverage:
        if not isinstance(item, dict) or item.get("reason_code") != "source_parse_failed":
            continue
        detail = item.get("detail")
        error_class = detail.get("error_class") if isinstance(detail, dict) else None
        return {"error_class": error_class} if isinstance(error_class, str) and error_class else {}
    return {}


def _build_source_failure_evidence(source_path: Path, *, detail: dict | None = None):
    """壊れた現行Office/PDFを検索可能なsource-level failed coverageへする。"""
    from .. import legacy_provenance

    return legacy_provenance.build_unavailable_evidence(
        source_path,
        status="failed",
        reason_code="source_parse_failed",
        detected_kind=f"{source_path.suffix.lower().lstrip('.') or 'unknown'}_source_document",
        object_id="source-parse-failure",
        detail=detail,
    )


def _stamp_rule_only_rag_markdown(markdown: str) -> str:
    """rag.md 書込直前に `生成手段: 規則` を刻む（rag.md は必ずこの申告を持つ）。

    sync 経路は規則版を即時生成するだけで LLM は呼ばない。LLM 成形は取り込み後のバックグラウンド
    （`llm_render.run_world_pass`）が `生成手段: 規則` を目印に拾って行う。
    """
    from .. import llm_render
    return llm_render.stamp_rule_only(markdown)
