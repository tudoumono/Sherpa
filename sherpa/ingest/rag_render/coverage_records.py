"""未対応・失敗の範囲（coverage）を出典に付け、位置つきの record にする。"""
from __future__ import annotations

import json
from typing import Any

from .. import evidence_ir; from ..doc_context import core
from . import base, record_base


def _coverage_payload(item: evidence_ir.CoverageItem) -> dict:
    return {
        "coverage_id": item.coverage_id,
        "coverage_status": item.status,
        "content_basis": item.content_basis,
        "reason_code": item.reason_code,
    }


def _enrich_record_citations(records: list[dict], ir: evidence_ir.EvidenceIR) -> None:
    """Evidence参照へcoverage結果を付与し、検索後も未解釈/未対応を判別可能にする。"""
    elements = {element.element_id: element for element in ir.elements}
    coverage = {item.coverage_id: item for item in ir.coverage}
    for record in records:
        for citation in record.get("citations", []):
            item = None
            evidence_id = citation.get("evidence_id")
            if isinstance(evidence_id, str) and evidence_id in elements:
                item = coverage.get(elements[evidence_id].coverage_id)
            coverage_id = citation.get("coverage_id")
            if item is None and isinstance(coverage_id, str):
                item = coverage.get(coverage_id)
            if item is not None:
                citation.update(_coverage_payload(item))


def _coverage_notice_records(ir: evidence_ir.EvidenceIR, source_name: str) -> list[dict]:
    """content-bearingな未対応/失敗を、件数summaryだけでなくlocator付きrecordへする。"""
    records: list[dict] = []
    for index, item in enumerate(ir.coverage, start=1):
        if item.status not in {"unsupported", "failed"}:
            continue
        basis = item.content_basis
        if basis == "none":
            continue
        reason = item.reason_code or "unspecified"
        detected_kind = getattr(item, "detected_kind", None) or item.scope
        locator = base._compact_locator(item.locator)
        location = json.dumps(locator, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        status_label = "未対応" if item.status == "unsupported" else "抽出失敗"
        safe_reference_detail: list[dict[str, Any]] = []
        if reason in {"asset_binding_failed", "external_image_reference_not_fetched"}:
            references = item.detail.get("references") if isinstance(item.detail, dict) else None
            if isinstance(references, list):
                for reference in references:
                    if not isinstance(reference, dict):
                        continue
                    safe_reference_detail.append({
                        key: reference[key]
                        for key in (
                            "relationship_id", "relationship_attribute", "relationship_type", "target_mode",
                            "external_target_sha256", "binding_status", "asset_role", "vml_element",
                        )
                        if reference.get(key) not in (None, "")
                    })
        reference_text = (
            ", references=" + json.dumps(safe_reference_detail, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if safe_reference_detail else ""
        )
        exact = f"{status_label}: kind={detected_kind}, reason={reason}, locator={location}{reference_text}"
        semantic = (
            f"原本「{source_name}」には、{detected_kind}として検知した内容があるが、"
            f"変換結果は{status_label}である。理由コードは{reason}、原本位置は{location}である。"
            "内容を抽出済みとは扱わない。"
        )
        if safe_reference_detail:
            semantic += f" 画像relationshipの安全化済み情報は{reference_text.removeprefix(', ')}である。"
        # サイズ/セル数系ガードは実測値を平文に含める（上限値と実測値が分かれば対処を判断できる）
        detail = item.detail if isinstance(item.detail, dict) else {}
        if reason == "cell_count_exceeded":
            measured, cap = detail.get("measured_cells"), detail.get("cap_cells")
            if isinstance(measured, int) and isinstance(cap, int):
                semantic += (
                    f" セル数が多すぎるため取り込み対象外である（上限{cap}セル・このファイル約{measured}セル）。")
        elif reason == "password_protected":
            semantic += " パスワード付きで中身を読めないため取り込み対象外である（資料名だけを検索に載せる）。"
        elif reason == "uncompressed_size_exceeded":
            measured, cap = detail.get("measured_bytes"), detail.get("cap_bytes")
            if isinstance(measured, int) and isinstance(cap, int):
                semantic += (
                    " 展開後サイズが大きすぎるため取り込み対象外である"
                    f"（上限{cap // (1024 * 1024)}MiB・このファイル約{measured // (1024 * 1024)}MiB）。")
        piece = {
            "semantic": semantic,
            "markdown": exact + "\n\n" + semantic,
            "exact": exact,
            "evidence_id": None,
            "coverage_id": item.coverage_id,
            "coverage_status": item.status,
            "content_basis": basis,
            "reason_code": reason,
            "locator": locator,
            "header_path": [],
            "text_span": None,
            "relations": [],
            "identifier_mentions": [],
            "identifier_metadata_complete": True,
            "identifier_mention_count": 0,
            "identifier_mention_overflow_count": 0,
            "identifier_mention_limit": core.IDENTIFIER_MAX_MENTIONS_PER_CHUNK,
        }
        if safe_reference_detail:
            piece["object_metadata"] = {"image_references": safe_reference_detail}
        records.append(record_base._base_record(
            source_hash=ir.source.content_hash,
            kind="coverage_notice",
            logical_record_id=base._stable_id("logical-coverage-notice", ir.source.content_hash, item.coverage_id),
            group_index=1,
            group_count=1,
            section_path=["未抽出・未対応の原本要素"],
            pieces=[piece],
            sort_key=("~coverage-notice", index, 0, 0, 0, 0),
            source_name=source_name,
            document_context={"source_name": source_name},
        ))
    return records
