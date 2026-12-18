"""Evidence IR から rag.md と chunk を作る入口と、chunk の検証・書き出し。"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Mapping

from ... import json_io
from .. import ai_observation, evidence_ir; from ..doc_context import model, assemble
from ..gc_relax import relaxed_gc
from . import base, notes, element_aliases, coverage_records, figure_records, finalize, table_records, element_records


def validation_errors(ir: evidence_ir.EvidenceIR, result: base.RenderedEvidence) -> list[str]:
    errors: list[str] = []
    element_ids = {element.element_id for element in ir.elements}
    coverage_ids = {item.coverage_id for item in ir.coverage}
    cited_ids = {
        citation.get("evidence_id")
        for chunk in result.chunks
        for citation in chunk.get("citations", [])
    }
    expected_cells = {
        element.element_id for element in ir.elements
        if element.type == "cell" and base._value_text(element.value).strip()
    }
    missing_cells = expected_cells - cited_ids
    if missing_cells:
        errors.append(f"cell_coverage_missing:{len(missing_cells)}")
    expected_non_table = {
        element.element_id for element in ir.elements
        if element.type not in base._CONTAINER_TYPES and element.type != "cell"
    }
    missing_non_table = expected_non_table - cited_ids
    if missing_non_table:
        errors.append(f"element_coverage_missing:{len(missing_non_table)}")
    for chunk in result.chunks:
        if any(
            (
                citation.get("evidence_id") not in element_ids
                and citation.get("coverage_id") not in coverage_ids
            )
            for citation in chunk.get("citations", [])
        ):
            errors.append(f"unknown_evidence:{chunk.get('chunk_id')}")
        if not chunk.get("citations"):
            errors.append(f"citation_missing:{chunk.get('chunk_id')}")
        for relation in chunk.get("relations", []):
            if relation.get("source_id") not in element_ids or relation.get("target_id") not in element_ids:
                errors.append(f"relation_endpoint:{chunk.get('chunk_id')}")
        if not isinstance(chunk.get("source_rel_path"), str) or not chunk["source_rel_path"]:
            errors.append(f"source_rel_path_missing:{chunk.get('chunk_id')}")
        if chunk.get("evidence_tier") != "canonical":
            errors.append(f"canonical_tier_missing:{chunk.get('chunk_id')}")
        if not isinstance(chunk.get("coverage_statuses"), list):
            errors.append(f"coverage_statuses_missing:{chunk.get('chunk_id')}")
        if not isinstance(chunk.get("has_unresolved_coverage"), bool):
            errors.append(f"unresolved_flag_missing:{chunk.get('chunk_id')}")
        if not isinstance(chunk.get("needs_optional_vision"), bool):
            errors.append(f"vision_flag_missing:{chunk.get('chunk_id')}")
    cited_coverage_ids = {
        citation.get("coverage_id")
        for chunk in result.chunks
        for citation in chunk.get("citations", [])
    }
    unresolved_coverage_ids = {
        item.coverage_id
        for item in ir.coverage
        if item.status in {"unsupported", "failed"} and item.content_basis != "none"
    }
    missing_notices = unresolved_coverage_ids - cited_coverage_ids
    if missing_notices:
        errors.append(f"coverage_notice_missing:{len(missing_notices)}")
    by_logical: dict[str, list[dict]] = defaultdict(list)
    for chunk in result.chunks:
        by_logical[chunk["logical_record_id"]].append(chunk)
    for logical_id, chunks in by_logical.items():
        expected_count = chunks[0]["field_group_count"]
        indexes = sorted(chunk["field_group_index"] for chunk in chunks)
        if len(chunks) != expected_count or indexes != list(range(1, expected_count + 1)):
            errors.append(f"field_group_incomplete:{logical_id}")
        expected_siblings = {chunk["chunk_id"] for chunk in chunks}
        for chunk in chunks:
            if set(chunk["sibling_chunk_ids"]) != expected_siblings - {chunk["chunk_id"]}:
                errors.append(f"sibling_mismatch:{chunk['chunk_id']}")
    # renderer自身がMarkdown pipe tableを作らない。原値中のliteral pipeは保存対象なので禁止しない。
    if any(line.startswith("| ") and line.endswith(" |") for line in result.markdown.splitlines()):
        errors.append("generated_pipe_table")
    # rag.md のアンカーと jsonl の chunk_id は 1:1 でなければならない（崩れていたら生成時に落とす）
    anchor_ids = set(re.findall(r"^<!-- chunk:(\S+) -->$", result.markdown, flags=re.MULTILINE))
    chunk_ids = {chunk["chunk_id"] for chunk in result.chunks}
    if anchor_ids != chunk_ids:
        errors.append("rag_md_anchor_mismatch")
    return sorted(set(errors))


@relaxed_gc
def render(
    ir: evidence_ir.EvidenceIR,
    *,
    source_name: str,
    observation_set: ai_observation.AIObservationSet | None = None,
    figure_texts: Mapping[str, list[list[str]]] | None = None,
    context: model.ContextIR | None = None,
) -> base.RenderedEvidence:
    """Evidence IRから同一record集合を経由してMarkdownとchunkを決定的に生成する。

    ``figure_texts``: メタファイル図の描画命令から取り出した文字（Evidence 要素ID → 図ごとの文字行）。
    ``context``: 保存済みの Context IR（`doc_context.storage.load_current` が今の Evidence と一致を確認したもの）。無ければ Evidence から作る。
    使った Context IR は戻り値の ``context`` に載る（呼び出し側が ir 層へ保存する）。
    """
    ir_errors = evidence_ir.validation_errors(ir)
    if ir_errors:
        raise ValueError("invalid Evidence IR: " + ",".join(ir_errors))
    incomplete_scans = [
        item for item in ir.coverage
        if item.status == "unsupported" and item.reason_code == "scan_cap_reached"
    ]
    if incomplete_scans:
        raise ValueError(f"incomplete source scan: {len(incomplete_scans)}")
    if observation_set is not None:
        observation_errors = ai_observation.validation_errors(observation_set, ir=ir)
        if observation_errors:
            raise ValueError("invalid AI Observation Set: " + ",".join(observation_errors))
    if context is None:
        context = assemble.build(ir, source_name=source_name)
    elements = {element.element_id: element for element in ir.elements}
    aliases, suppressed = element_aliases._element_aliases(ir, elements)
    relation_notes = notes._relation_notes(ir, elements)
    records = table_records._table_records(ir, context, aliases, relation_notes) + element_records._non_table_records(
        ir, context, aliases, suppressed, relation_notes)
    records.extend(coverage_records._coverage_notice_records(ir, source_name))
    records.extend(figure_records._flow_diagram_records(ir, context))
    if figure_texts:
        records.extend(figure_records._figure_text_records(ir, context, figure_texts))
    if observation_set is not None:
        records.extend(figure_records._ai_observation_records(ir, context, observation_set))
    records.sort(key=lambda record: record["_sort_key"])
    finalize._apply_pdf_document_context(records, ir)
    finalize._apply_hidden_sheet_visibility(records, ir)
    coverage_records._enrich_record_citations(records, ir)
    summary = dict(sorted(Counter(item.status for item in ir.coverage).items()))
    chunks = finalize._finalize_chunks(ir, records, source_rel_path=source_name)
    result = base.RenderedEvidence(
        markdown=finalize._markdown(ir, source_name, records, summary, observation_set),
        chunks=chunks,
        coverage_summary=summary,
        context=context,
    )
    errors = validation_errors(ir, result)
    if errors:
        raise ValueError("invalid rendered Evidence: " + ",".join(errors))
    return result


@relaxed_gc
def write_chunks_atomic(path: str | Path, chunks: list[dict]) -> Path:
    """chunk配列を巨大な中間文字列へ複製せず、1件ずつgzipのJSONLへ原子書込する（設計: docs/design/rag.md「派生物」）。"""
    target = Path(path)
    with json_io.atomic_gzip_text_writer(target) as stream:
        stream.writelines(_chunk_lines(chunks))
    return target


def _chunk_lines(chunks: list[dict]):
    for chunk in chunks:
        yield json.dumps(chunk, ensure_ascii=False, sort_keys=True)
        yield "\n"


def chunks_gzip_bytes(chunks: list[dict]) -> bytes:
    """`write_chunks_atomic` が書くのと同じ gzip バイト列（別プロセスで直列化して親が書くとき用）。"""
    return json_io.gzip_text_bytes(_chunk_lines(chunks))
