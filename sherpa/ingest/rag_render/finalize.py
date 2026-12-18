"""record を chunk に仕上げ（ID・文書の文脈・非表示シート）、rag.md を組む。"""
from __future__ import annotations

from collections import defaultdict

from .. import ai_observation, evidence_ir, observation_vocab, pdf_chunking; from ..doc_context import core
from . import base


def _citations_for_jsonl(citations: list[dict]) -> list[dict]:
    """jsonl のチャンク行へ載せる citation。セルの値の内訳（`object_metadata.excel_value`）は evidence.json にあるので載せない。"""
    out: list[dict] = []
    for citation in citations:
        metadata = citation.get("object_metadata")
        if not isinstance(metadata, dict) or "excel_value" not in metadata:
            out.append(citation)
            continue
        slim = {k: v for k, v in citation.items() if k != "object_metadata"}
        rest = {k: v for k, v in metadata.items() if k != "excel_value"}
        if rest:
            slim["object_metadata"] = rest
        out.append(slim)
    return out


def _chunk_id_for_record(source_hash: str, record: dict) -> str:
    """record の決定的 chunk_id。`_finalize_chunks`（jsonl）と `_markdown`（rag.md アンカー）が同じ式で計算し、1:1 になる。"""
    return base._stable_id("rag-chunk", source_hash, record["record_id"], base.RAG_CHUNKER_VERSION)


def _apply_pdf_document_context(records: list[dict], ir: evidence_ir.EvidenceIR) -> None:
    """PDF の各レコードへ、原本から確かめられた文書の題名・文書番号・版を本文の外（出所の次の行）に添える。

    設計: docs/design/rag.md「チャンク化の考え方」。値の決め方は `pdf_chunking.document_context`。
    守ること: 本文（exact_text）は変えない。本文に既にある値は添えない。
    """
    if ir.source.file_type != "pdf":
        return
    info_title = next((element.extension.get("document_info_title") for element in ir.elements
                       if element.type == "page" and element.locator.page == 1), None)
    page_boxes = {
        element.locator.page: [float(value) for value in element.locator.bbox]
        for element in ir.elements
        if element.type == "page" and element.locator.page is not None and element.locator.bbox
    }
    found = pdf_chunking.document_context(
        [element for element in ir.elements if pdf_chunking.eligible(element)], page_boxes, info_title)
    items = [(label, value) for label, value in
             (("文書", found.title), ("文書番号", found.number), ("版", found.version)) if value]
    if not items:
        return
    for record in records:
        body = pdf_chunking.comparable_text(record.get("exact_text") or "")
        lines = [f"{label}: 「{value}」" for label, value in items
                 if pdf_chunking.comparable_text(value) not in body]
        if not lines:
            continue
        for key in ("semantic_text", "markdown_text"):
            text = record.get(key)
            if not isinstance(text, str):
                continue
            parts = text.split("\n")
            at = next((index + 1 for index, line in enumerate(parts) if line.startswith("出所: ")), 0)
            record[key] = "\n".join(parts[:at] + lines + parts[at:])


def _apply_hidden_sheet_visibility(records: list[dict], ir: evidence_ir.EvidenceIR) -> None:
    """非表示シート（`sheet` 要素の `hidden_sheet`/`very_hidden`）を、そのシート由来の全レコードへ KV 行として伝播する。

    `sheet` 要素はレコード化されないため、伝播が無いと非表示であることが rag.md に現れない。
    チャンクは断片単独で自己完結するため、シート先頭だけでなく各レコードに足す。非表示という事実だけを平文で述べる。
    """
    hidden: dict[str, str] = {}
    for element in ir.elements:
        if element.type == "sheet" and element.visibility == "hidden" and element.locator.sheet:
            reason = element.extension.get("visibility_reason")
            hidden[element.locator.sheet] = (
                "完全非表示のシートにあります（通常の操作では再表示できません）"
                if reason == "very_hidden" else "非表示のシートにあります")
    if not hidden:
        return
    for record in records:
        sheet = ((record.get("region_context") or {}).get("sheet")
                 or (record.get("document_context") or {}).get("sheet"))
        label = hidden.get(sheet) if isinstance(sheet, str) else None
        if not label:
            continue
        line = observation_vocab.say("sheet_visibility", label=label)
        for key in ("semantic_text", "markdown_text"):
            text = record.get(key)
            if isinstance(text, str) and line not in text:
                record[key] = text + "\n" + line


def _finalize_chunks(
    ir: evidence_ir.EvidenceIR,
    records: list[dict],
    *,
    source_rel_path: str,
) -> list[dict]:
    chunks: list[dict] = []
    ids = [_chunk_id_for_record(ir.source.content_hash, record) for record in records]
    by_logical: dict[str, list[str]] = defaultdict(list)
    for record, chunk_id in zip(records, ids, strict=True):
        by_logical[record["logical_record_id"]].append(chunk_id)
    for index, (record, chunk_id) in enumerate(zip(records, ids, strict=True)):
        siblings = [item for item in by_logical[record["logical_record_id"]] if item != chunk_id]
        coverage_statuses = sorted({
            status
            for citation in record.get("citations", [])
            if isinstance((status := citation.get("coverage_status")), str) and status
        })
        content_bases = {
            basis
            for citation in record.get("citations", [])
            if isinstance((basis := citation.get("content_basis")), str) and basis
        }
        has_raster_asset = any(
            isinstance(asset, dict) and asset.get("asset_role") == "shape_fill"
            for citation in record.get("citations", [])
            if isinstance(citation.get("object_metadata"), dict)
            for asset in citation["object_metadata"].get("assets", [])
            if isinstance(citation["object_metadata"].get("assets"), list)
        )
        chunk = {
            "chunk_id": chunk_id,
            "record_id": record["record_id"],
            "logical_record_id": record["logical_record_id"],
            "logical_block_id": record.get("logical_block_id", record["logical_record_id"]),
            "field_group_index": record["field_group_index"],
            "field_group_count": record["field_group_count"],
            "sibling_chunk_ids": siblings,
            "previous_chunk_id": ids[index - 1] if index > 0 else None,
            "next_chunk_id": ids[index + 1] if index + 1 < len(ids) else None,
            "content_type": record["kind"],
            "section_path": record["section_path"],
            "body": record["exact_text"],
            "citations": _citations_for_jsonl(record["citations"]),
            "relations": record.get("relations", []),
            "source_rel_path": source_rel_path,
            "coverage_statuses": coverage_statuses,
            "has_unresolved_coverage": bool({"metadata_only", "unsupported", "failed"} & set(coverage_statuses)),
            "needs_optional_vision": "pixel_only" in content_bases or has_raster_asset,
            "evidence_tier": "canonical",
            "source_content_hash": ir.source.content_hash,
            "renderer_version": base.RAG_RENDERER_VERSION,
            "chunker_version": base.RAG_CHUNKER_VERSION,
            "context_schema_version": core.CONTEXT_IR_SCHEMA_VERSION,
            "context_analyzer_version": (
                core.DOCX_CONTEXT_ANALYZER_VERSION if ir.source.file_type == "docx" else
                core.PPTX_CONTEXT_ANALYZER_VERSION if ir.source.file_type == "pptx" else
                core.PDF_CONTEXT_ANALYZER_VERSION if ir.source.file_type == "pdf" else
                core.CONTEXT_ANALYZER_VERSION
            ),
            "identifier_role_analyzer_version": core.IDENTIFIER_ROLE_ANALYZER_VERSION,
            "identifier_metadata_schema_version": core.IDENTIFIER_METADATA_SCHEMA_VERSION,
            "identifier_mentions": record.get("identifier_mentions", []),
            "identifier_metadata_complete": record.get("identifier_metadata_complete", True),
            "identifier_mention_count": record.get("identifier_mention_count", 0),
            "identifier_mention_overflow_count": record.get("identifier_mention_overflow_count", 0),
            "identifier_mention_limit": record.get(
                "identifier_mention_limit", core.IDENTIFIER_MAX_MENTIONS_PER_CHUNK,
            ),
            "record_identity_values_exact": record.get("record_identity_values_exact", []),
            "reference_values_exact": record.get("reference_values_exact", []),
            "unclassified_identifier_values_exact": record.get("unclassified_identifier_values_exact", []),
        }
        for key in ("parent_id", "source_name", "document_context", "region_context", "record_keys",
                    "related_record_ids", "context_confidence", "ai_observation", "observation_lines"):
            value = record.get(key)
            if value not in (None, {}, []):
                chunk[key] = value
        chunks.append(chunk)
    return chunks


def _markdown(
    ir: evidence_ir.EvidenceIR,
    source_name: str,
    records: list[dict],
    summary: dict[str, int],
    observation_set: ai_observation.AIObservationSet | None = None,
) -> str:
    lines = [
        "# AI検索用文書",
        "",
        f"原本: {source_name}",
        f"原本形式: {ir.source.file_type}",
        f"原本SHA-256: {ir.source.content_hash.removeprefix('sha256:')}",
        f"変換プロファイル: {ir.parser_profile} / {base.RAG_RENDERER_VERSION}",
        ("抽出範囲: " + "、".join(f"{key}={value}" for key, value in sorted(summary.items()))),
        "",
    ]
    if observation_set is not None:
        lines.extend([
            f"採用AI観測Set: {observation_set.observation_set_hash}",
            f"AI観測生成元: {observation_set.provider}/{observation_set.model}（{observation_set.execution_mode}）",
            "AI観測は原本確定値ではない。",
            "",
        ])
    last_section: tuple[str, ...] | None = None
    for record in records:
        # このチャンクの見出し類より前にアンカーを置く（索引時はアンカー間をチャンクの索引本文にし、見出しも検索文脈に含める）
        chunk_id = _chunk_id_for_record(ir.source.content_hash, record)
        lines.append(f"<!-- chunk:{chunk_id} -->")
        section = tuple(record["section_path"])
        if section != last_section:
            lines.extend(["## " + " / ".join(section), ""])
            region_range = record.get("region_context", {}).get("cell_range")
            if region_range:
                lines.extend([f"原本領域: {region_range}", ""])
            last_section = section
        key_heading = " / ".join(
            f"{item['label'].split(' > ')[-1]}「{item['value']}」"
            for item in record.get("record_keys", [])
        )
        if key_heading:
            suffix = (f"（分割 {record['field_group_index']}/{record['field_group_count']}）"
                      if record["field_group_count"] > 1 else "")
            lines.extend([f"### {key_heading}{suffix}", ""])
        elif record["field_group_count"] > 1:
            lines.extend([
                f"### 同一論理レコードの分割 {record['field_group_index']}/{record['field_group_count']}", "",
            ])
        lines.extend([record["markdown_text"], ""])
    return "\n".join(lines).rstrip() + "\n"
