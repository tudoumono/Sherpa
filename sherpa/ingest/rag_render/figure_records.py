"""AI 観測・メタファイル図の文字・フロー図（Mermaid）を独立の record にする。"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Mapping

from .. import ai_observation, evidence_ir, mermaid_render, observation_vocab; from ..doc_context import model
from . import base, identifiers, record_base, context_labels


def _ai_observation_records(
    ir: evidence_ir.EvidenceIR,
    ctx: model.ContextIR,
    observation_set: ai_observation.AIObservationSet,
) -> list[dict]:
    """採用済みAI観測をCanonical値と混ぜず、対象画像へcitationできる独立recordにする。"""
    elements = {element.element_id: element for element in ir.elements}
    inputs = {item.input_id: item for item in observation_set.inputs}
    usable = ai_observation.answer_observations(observation_set)
    grouped: dict[str, list[ai_observation.AIObservation]] = defaultdict(list)
    for observation in usable:
        grouped[observation.input_id].append(observation)

    records: list[dict] = []
    for input_id, observations in sorted(grouped.items()):
        observation_input = inputs[input_id]
        target = elements[observation_input.target_evidence_id]
        section_path = context_labels._element_section_path(ir, ctx, target)
        section_text = "の".join(section_path)
        logical_record_id = base._stable_id(
            "logical-ai-observation",
            ir.source.content_hash,
            observation_set.observation_set_hash,
            input_id,
        )
        for index, observation in enumerate(observations, start=1):
            verification = "数値は検証済み" if observation.numeric_verified else "数値は未検証"
            body = "AI画像観測（原本確定値ではない）\n観測内容: " + observation.text
            semantic = (
                "AI画像観測（原本確定値ではない）。"
                f"原本「{Path(ctx.source_name).name}」の{section_text}にある画像について、"
                f"{observation_set.provider}/{observation_set.model}が観測した候補事実である。"
                f"観測内容は「{observation.text}」。信頼度は{observation.confidence:.2f}で、{verification}である。"
                "Canonical Evidenceの値ではなく、回答時はAI観測であることを明示する。"
            )
            piece = {
                "semantic": semantic,
                "markdown": body + "\n\n" + semantic,
                "exact": body,
                "evidence_id": target.element_id,
                "locator": base._compact_locator(target.locator),
                "header_path": [],
                "text_span": None,
                "relations": [],
                "evidence_state": {"visibility": target.visibility, "lifecycle": target.lifecycle},
                "object_metadata": {
                    "asset_sha256": target.extension.get("asset_sha256"),
                    "media_part": target.extension.get("media_part"),
                },
            }
            record = record_base._base_record(
                source_hash=ir.source.content_hash,
                kind="ai_observation",
                logical_record_id=logical_record_id,
                group_index=index,
                group_count=len(observations),
                section_path=section_path,
                pieces=[piece],
                sort_key=record_base._record_sort_key(target.locator, target.order, 0, 10_000 + index),
                parent_id=target.parent_id,
                source_name=Path(ctx.source_name).name,
                document_context={
                    "source_name": Path(ctx.source_name).name,
                    "sheet": target.locator.sheet,
                    "slide": target.locator.slide,
                    "page": target.locator.page,
                },
                context_confidence=observation.confidence,
            )
            record["ai_observation"] = {
                "observation_id": observation.observation_id,
                "observation_set_hash": observation_set.observation_set_hash,
                "schema_version": observation_set.schema_version,
                "resolver_version": ai_observation.AI_OBSERVATION_RESOLVER_VERSION,
                "input_id": input_id,
                "input_asset_sha256": observation_input.asset_sha256,
                "provider": observation_set.provider,
                "model": observation_set.model,
                "model_revision": observation_set.model_revision,
                "execution_mode": observation_set.execution_mode,
                "prompt_schema_version": observation_set.prompt_schema_version,
                "preprocessing_profile": observation_set.preprocessing_profile,
                "response_hash": observation_set.response_hash,
                "kind": observation.kind,
                "pixel_bbox": observation.pixel_bbox,
                "confidence": observation.confidence,
                "numeric_verified": observation.numeric_verified,
                "evidence_status": "ai_observed",
                "attributes": observation.attributes,
            }
            records.append(record)
    return records


FIGURE_TEXT_BODY_MARKER = "図の中の文字（元の値）"


def _figure_text_records(
    ir: evidence_ir.EvidenceIR,
    ctx: model.ContextIR,
    figure_texts: Mapping[str, list[list[str]]],
) -> list[dict]:
    """メタファイル図（WMF/EMF）の描画命令に載っていた文字を、図の位置の独立recordにする。

    AI観測と違い画素の読み取りではなく原本の描画命令にある文字列そのもの（元の値）。
    ``figure_texts`` は Evidence 要素ID → 図ごとの文字行のリスト。
    """
    elements = {element.element_id: element for element in ir.elements}
    records: list[dict] = []
    for element_id, blocks in sorted(figure_texts.items()):
        target = elements.get(element_id)
        if target is None:
            continue
        section_path = context_labels._element_section_path(ir, ctx, target)
        section_text = "の".join(section_path)
        valid_blocks = [[line for line in block if line.strip()] for block in blocks]
        valid_blocks = [block for block in valid_blocks if block]
        for index, lines in enumerate(valid_blocks, start=1):
            logical_record_id = base._stable_id("logical-figure-text", ir.source.content_hash, element_id, index)
            body = FIGURE_TEXT_BODY_MARKER + "\n" + "\n".join(lines)
            semantic = (
                f"原本「{Path(ctx.source_name).name}」の{section_text}にある図（WMF/EMF）に描かれていた文字"
                f"（描画命令の元の値）。内容は「{' / '.join(lines)}」である。"
            )
            piece = {
                "semantic": semantic,
                "markdown": body,
                "exact": "\n".join(lines),
                "evidence_id": target.element_id,
                "locator": base._compact_locator(target.locator),
                "header_path": [],
                "text_span": None,
                "relations": [],
                "evidence_state": {"visibility": target.visibility, "lifecycle": target.lifecycle},
                "object_metadata": {
                    "asset_sha256": target.extension.get("asset_sha256"),
                    "media_part": target.extension.get("media_part"),
                },
            }
            records.append(record_base._base_record(
                source_hash=ir.source.content_hash,
                kind="figure_text",
                logical_record_id=logical_record_id,
                group_index=1,
                group_count=1,
                section_path=section_path,
                pieces=[piece],
                sort_key=record_base._record_sort_key(target.locator, target.order, 0, 5_000 + index),
                parent_id=target.parent_id,
                source_name=Path(ctx.source_name).name,
                document_context={
                    "source_name": Path(ctx.source_name).name,
                    "sheet": target.locator.sheet,
                    "slide": target.locator.slide,
                    "page": target.locator.page,
                },
            ))
    return records


# フロー図 record を識別する本文マーカー（`llm_render._is_ai_observation_body` と同型）
FLOW_DIAGRAM_BODY_MARKER = "フロー図（機械生成・Mermaid）"


def _flow_diagram_records(ir: evidence_ir.EvidenceIR, ctx: model.ContextIR) -> list[dict]:
    """コンテナ（シート/スライド）単位で、図形＋コネクタから Mermaid flowchart を 1 record にする。

    既存の要素単位 record（`_non_table_records`）は変えず、追加の可視化表現として出す。
    図を構成する全要素（ノード＋未接続分を含む全コネクタ）を自己完結で citation する。
    """
    elements = {element.element_id: element for element in ir.elements}
    containers = [element for element in ir.elements if element.type in {"sheet", "slide"}]
    if not containers:
        return []

    nodes_by_container = _flow_nodes_by_container(ir, elements)

    records: list[dict] = []
    for container in containers:
        record = _flow_diagram_record(ir, ctx, elements, container, nodes_by_container.get(container.element_id, []))
        if record is not None:
            records.append(record)
    return records


def _flow_nodes_by_container(
    ir: evidence_ir.EvidenceIR,
    elements: dict[str, evidence_ir.EvidenceElement],
) -> dict[str, list[evidence_ir.EvidenceElement]]:
    """図の候補になる要素を、属する直近のシート/スライドごとに文書順で分ける。"""
    # 要素ごとの直近のsheet/slide祖先をO(n)で求める（groupの深いネストでも全木再走査しない）。
    container_of: dict[str, str | None] = {}

    def _root_container(element_id: str) -> str | None:
        if element_id in container_of:
            return container_of[element_id]
        container_of[element_id] = None  # 循環防止の一時値
        element = elements.get(element_id)
        result: str | None = None
        if element is not None:
            if element.type in {"sheet", "slide"}:
                result = element_id
            elif element.parent_id is not None:
                result = _root_container(element.parent_id)
        container_of[element_id] = result
        return result

    candidate_types = {"shape", "textbox", "connector", "picture", "graphic_frame", "chart", "smartart", "ole_object"}
    nodes_by_container: dict[str, list[evidence_ir.EvidenceElement]] = defaultdict(list)
    for element in ir.elements:
        if element.type not in candidate_types:
            continue
        container_id = _root_container(element.element_id)
        if container_id is not None:
            nodes_by_container[container_id].append(element)
    return nodes_by_container


def _flow_diagram_record(
    ir: evidence_ir.EvidenceIR,
    ctx: model.ContextIR,
    elements: dict[str, evidence_ir.EvidenceElement],
    container: evidence_ir.EvidenceElement,
    container_elements: list[evidence_ir.EvidenceElement],
) -> dict | None:
    """コンテナ 1 つ分のフロー図の record を作る。図にならなければ None。"""
    container_ids = {element.element_id for element in container_elements}
    connects_to = [
        relation for relation in ir.relations
        if relation.type == "connects_to"
        and relation.extension.get("ends", observation_vocab.ENDS_BOTH) == observation_vocab.ENDS_BOTH
        and relation.source_id in container_ids and relation.target_id in container_ids
    ]
    overlaps = [
        relation for relation in ir.relations
        if relation.type == "overlaps"
        and (relation.source_id in container_ids or relation.target_id in container_ids)
    ]
    mermaid = mermaid_render.render_flowchart(
        container_elements, connects_to, overlaps=overlaps, elements_by_id=elements)
    if mermaid is None:
        return None

    node_ids = {endpoint for relation in connects_to for endpoint in (relation.source_id, relation.target_id)}
    connector_ids = {element.element_id for element in container_elements if element.type == "connector"}
    participant_ids = node_ids | connector_ids
    participants = sorted(
        (elements[element_id] for element_id in participant_ids),
        key=lambda element: (element.order, element.element_id),
    )
    primary, extra = participants[0], participants[1:]

    section_path = context_labels._element_section_path(ir, ctx, container)
    source_name = Path(ctx.source_name).name
    source_line = "出所: " + " / ".join([f"原本「{source_name}」", *section_path])
    prose = f"原本「{source_name}」の{'の'.join(section_path)}にある図形とコネクタから機械的に生成したフロー図である。"
    body = "\n".join([FLOW_DIAGRAM_BODY_MARKER, source_line, prose, "", f"```mermaid\n{mermaid}```"])
    piece = {
        "semantic": body,
        "markdown": body,
        "exact": mermaid,
        "evidence_id": primary.element_id,
        "locator": base._compact_locator(primary.locator),
        "header_path": [],
        "text_span": None,
        "relations": [],
        "extra_citations": [record_base._alias_citation(element) for element in extra],
        **identifiers._extract_identifier_metadata(
            mermaid,
            field_label="",
            evidence_id=primary.element_id,
            locator=primary.locator,
        ),
    }
    return record_base._base_record(
        source_hash=ir.source.content_hash,
        kind="flow_diagram",
        logical_record_id=base._stable_id("logical-flow-diagram", ir.source.content_hash, container.element_id),
        group_index=1,
        group_count=1,
        section_path=section_path,
        pieces=[piece],
        sort_key=record_base._record_sort_key(container.locator, 100_000, 0, 0),
        parent_id=container.element_id,
        source_name=ctx.source_name,
        document_context={
            "source_name": source_name,
            "sheet": container.locator.sheet,
            "slide": container.locator.slide,
        },
    )
