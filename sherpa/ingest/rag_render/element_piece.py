"""表以外の要素（文字・図形・画像）1 つを record の片にする。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import evidence_ir, observation_vocab, shape_overlay
from . import base, identifiers, excel_values, notes


def _asset_href(source_name: str, element: evidence_ir.EvidenceElement) -> str | None:
    digest = element.extension.get("asset_sha256")
    media_part = element.extension.get("media_part")
    if not isinstance(digest, str):
        return None
    suffix = (
        Path(media_part).suffix.lower() if isinstance(media_part, str)
        else element.extension.get("asset_extension", ".bin")
    )
    suffix = suffix if isinstance(suffix, str) and suffix.startswith(".") else ".bin"
    return f"{Path(source_name).name}.assets/{digest}{suffix}"


def _shape_fill_assets(source_name: str, element: evidence_ir.EvidenceElement) -> list[dict[str, Any]]:
    """DrawingML/VML画像fillの全参照をcitation可能な形へ正規化する。"""
    raw_assets = element.extension.get("assets")
    candidates = raw_assets if isinstance(raw_assets, list) and raw_assets else [element.extension]
    assets: list[dict[str, Any]] = []
    for index, candidate in enumerate(candidates, start=1):
        if not isinstance(candidate, dict):
            continue
        role = candidate.get("asset_role") or element.extension.get("asset_role")
        digest = candidate.get("asset_sha256")
        if role != "shape_fill" or not isinstance(digest, str) or not digest:
            continue
        media_part = candidate.get("media_part")
        suffix = (
            Path(media_part).suffix.lower() if isinstance(media_part, str)
            else candidate.get("asset_extension", ".bin")
        )
        suffix = suffix if isinstance(suffix, str) and suffix.startswith(".") else ".bin"
        asset = {
            "asset_index": index,
            "asset_role": "shape_fill",
            "asset_sha256": digest,
            "asset_href": f"{Path(source_name).name}.assets/{digest}{suffix}",
        }
        for key in ("media_part", "relationship_id", "pixel_size", "vml_element"):
            value = candidate.get(key)
            if value not in (None, ""):
                asset[key] = value
        assets.append(asset)
    return assets


_ELEMENT_TYPE_LABELS = {
    "heading": "見出し",
    "paragraph": "本文",
    "textbox": "テキストボックス",
    "floating_textbox": "浮動テキストボックス",
    "hidden_text": "非表示文字",
    "deleted_text": "削除履歴文字",
    "comment": "コメント",
    "hyperlink": "ハイパーリンク",
    "header": "ヘッダー",
    "footer": "フッター",
    "footnote": "脚注",
    "endnote": "文末脚注",
    "shape": "図形",
    "notes": "発表者ノート",
    "connector": "コネクタ",
    "graphic_frame": "図表オブジェクト",
    "chart": "グラフ",
    "chart_data": "グラフ原本情報",
    "positioned_text": "配置文字",
    "text_object": "PDFテキスト層",
}


@dataclass
class _PieceText:
    """片の本文（semantic・markdown）と、基底文に続く付随情報（relation 叙述文/Excel ノート KV/状態 KV/shape-fill asset 説明）の尾。

    尾は `_non_table_records` の長文分割で本文だけに上書きされた際、先頭 chunk へ引き継ぐための複製。
    """

    semantic: str
    markdown: str
    metadata_tail: str = ""     # semanticへの追加分（markdownはこれ+markdown_tail）
    markdown_tail: str = ""     # markdown固有の追加分（画像リンク等・semanticには載せない）
    state_tail: str = ""        # metadata_tail のうち要素に結び付いた状態・重なり・前面/背面図形の行。長文分割では全片に付ける


def _element_piece(
    element: evidence_ir.EvidenceElement,
    elements: dict[str, evidence_ir.EvidenceElement],
    relations: list[evidence_ir.EvidenceRelation],
    source_name: str,
    section_path: list[str] | None = None,
    include_native_metadata: bool = False,
    relation_lines: list[Any] | None = None,
) -> dict | None:
    exact = base._value_text(element.value)
    excel_metadata = excel_values._excel_value_metadata(element)
    shape_fill_assets = _shape_fill_assets(source_name, element)
    section_text = "の".join(section_path) if section_path else base._section(element.locator)[0]
    document_context = f"原本「{Path(source_name).name}」の{section_text}"
    relation_texts, rendered_relations = _relation_texts(element, elements, relations)
    own_note = _own_note(element, include_native_metadata, relation_lines)

    if element.type in {"picture", "image_xobject"}:
        text = _picture_text(element, elements, source_name, document_context, relation_texts, own_note)
    elif exact:
        text = _exact_text(
            element, exact, excel_metadata, source_name, section_path,
            include_native_metadata, relation_lines, relation_texts,
        )
    elif relation_texts:
        identity = ""   # 本文の無い要素も、どの要素の関係かを自分のチャンクで言う（出所と自身の参照）
        if include_native_metadata:
            identity = ("出所: " + " / ".join([f"原本「{Path(source_name).name}」", *(section_path or base._section(element.locator))])
                        + "\n" + observation_vocab.say("self_ref", ref=notes._object_ref(element)) + "\n")
        semantic = identity + "。".join(relation_texts) + "。" + own_note
        text = _PieceText(semantic, semantic)
    else:
        # 値も関係もないobjectは存在自体を落とさない。
        semantic = f"{document_context}に{element.type}が存在する。" + own_note
        text = _PieceText(semantic, semantic)
    if shape_fill_assets:
        _append_shape_fill(text, element, shape_fill_assets)
    object_metadata = _object_metadata(element, include_native_metadata, shape_fill_assets)
    piece = {
        "semantic": text.semantic,
        "markdown": text.markdown,
        "exact": exact,
        "evidence_id": element.element_id,
        "locator": base._compact_locator(element.locator),
        "header_path": [],
        "text_span": {"start": 0, "end": len(exact), "index": 1, "count": 1},
        "relations": rendered_relations,
        "metadata_tail": text.metadata_tail,
        "state_tail": text.state_tail,
        "markdown_tail": text.markdown_tail,
        **identifiers._extract_identifier_metadata(
            exact,
            field_label="",
            evidence_id=element.element_id,
            locator=element.locator,
        ),
    }
    if include_native_metadata:
        piece["evidence_state"] = {"visibility": element.visibility, "lifecycle": element.lifecycle}
    if object_metadata:
        piece["object_metadata"] = object_metadata
    if excel_metadata is not None:
        piece.setdefault("object_metadata", {})["excel_value"] = excel_metadata
    return piece


def _relation_texts(
    element: evidence_ir.EvidenceElement,
    elements: dict[str, evidence_ir.EvidenceElement],
    relations: list[evidence_ir.EvidenceRelation],
) -> tuple[list[str], list[dict]]:
    """要素から出る関係ごとの文と、片に載せる関係の dict を、関係の並びの順に作る。"""
    outgoing = [relation for relation in relations if relation.source_id == element.element_id]
    relation_texts: list[str] = []
    rendered_relations: list[dict] = []
    for relation in outgoing:
        if relation.type == "overlaps" and relation.extension.get("coordinate_system") == shape_overlay.COORDINATE_SYSTEM:
            continue                 # Excel の図形とセルの重なりの数は Evidence に残し、片には placed_on の要約だけを書く
        target = elements.get(relation.target_id)
        if target is None:
            continue
        target_text = base._value_text(target.value).replace("\n", " ").strip()
        if len(target_text) > base._RELATION_TARGET_NAME_MAX:
            # 関係の文は対象を指すための名前。長い対象は全文がその要素自身の本文にあるので、ここでは省いた字数を明記する（チャンクの上限を守る）
            omitted = len(target_text) - base._RELATION_TARGET_NAME_MAX
            target_text = (target_text[:base._RELATION_TARGET_NAME_MAX]
                           + f"…（以下 {omitted} 字は対象の要素の本文に全文あり）")
        target_label = target_text or base._value_text(target.extension.get("name")) or target.type
        if not target_text and len(target_label) > base._RELATION_TARGET_NAME_MAX:
            # 本文の無い対象の名前も同じ上限で抑え、省いた字数を明記する（チャンクの上限を守る）
            omitted = len(target_label) - base._RELATION_TARGET_NAME_MAX
            target_label = target_label[:base._RELATION_TARGET_NAME_MAX] + f"…（以下 {omitted} 字を省略）"
        if relation.type == observation_vocab.RELATION_PLACED_ON:
            if (line := shape_overlay.placement_line(relation.extension)) is not None:
                relation_texts.append(line)
        elif relation.type == "overlaps":
            if element.extension.get("alpha") == 0:
                relation_texts.append(observation_vocab.say("relation_overlaps_hidden_by_alpha", target=target_label))
            else:
                relation_texts.append(observation_vocab.say("relation_overlaps"))
        elif relation.type == "connects_to":
            if relation.extension.get("direction") != observation_vocab.DIRECTION_ENDPOINT_ORDER_ONLY:
                relation_texts.append(observation_vocab.say("relation_connects", target=target_label))
        elif relation.type == "covered_by":
            relation_texts.append(observation_vocab.say("relation_covered_by"))
        elif relation.type == "painted_after" or (
                relation.type == observation_vocab.RELATION_COVERS
                and relation.extension.get("basis") != observation_vocab.BASIS_GEOMETRY):
            relation_texts.append(observation_vocab.say("relation_other", type=relation.type))
        rendered_relations.append({
            "type": relation.type,
            "source_id": relation.source_id,
            "target_id": relation.target_id,
            "evidence_ids": relation.evidence_ids,
            "confidence": relation.confidence,
            "target_locator": base._compact_locator(target.locator),
            "extension": relation.extension,
        })
    return relation_texts, rendered_relations


def _own_note(
    element: evidence_ir.EvidenceElement,
    include_native_metadata: bool,
    relation_lines: list[Any] | None,
) -> str:
    """本文を持たない要素の片に付ける、要素自身の関係・未解析の通知の行。"""
    # 関係（覆い・接続）と未解析の通知は、本文を持たない要素でも要素自身の行に残す。上限は状態の行と同じ。
    own_lines = list(relation_lines or ()) if include_native_metadata else []
    if element.type == "ole_object":
        name = base._value_text(element.extension.get("name")) or base._value_text(element.extension.get("prog_id")) or element.type
        own_lines.append(observation_vocab.say("notice_ole", name=name))
    return "".join("\n" + line for line in notes._occlusion_kv_lines({}, relation_lines=own_lines)) if own_lines else ""


def _picture_text(
    element: evidence_ir.EvidenceElement,
    elements: dict[str, evidence_ir.EvidenceElement],
    source_name: str,
    document_context: str,
    relation_texts: list[str],
    own_note: str,
) -> _PieceText:
    """画像の要素の片の本文（内容は未解釈として画像への参照を出す）。"""
    href = _asset_href(source_name, element)
    alt = element.extension.get("name") or f"画像 object {element.locator.object_id}"
    image_md = f"![{alt}（内容未解釈）]({href})" if href else f"画像「{alt}」（内容未解釈）"
    semantic = observation_vocab.say("picture_uninterpreted", context=document_context, alt=alt)
    if element.type == "image_xobject" and not any(
        candidate.locator.page == element.locator.page
        and candidate.type in {"text_object", "positioned_text", "cell"}
        and base._value_text(candidate.value).strip()
        for candidate in elements.values()
    ):
        semantic += " このページはテキスト層を持たず、内容取得にはOCRまたは画像理解が必要である。"
    if relation_texts:
        semantic += " " + "。".join(relation_texts) + "。"
    semantic += own_note
    return _PieceText(semantic, image_md + "\n\n" + semantic)


def _exact_text(
    element: evidence_ir.EvidenceElement,
    exact: str,
    excel_metadata: dict | None,
    source_name: str,
    section_path: list[str] | None,
    include_native_metadata: bool,
    relation_lines: list[Any] | None,
    relation_texts: list[str],
) -> _PieceText:
    """本文を持つ要素の片の本文と尾（関係の文・Excel の値の注記・状態と重なりの行）。"""
    metadata_tail = ""
    state_tail = ""
    type_label = (_ELEMENT_TYPE_LABELS.get(element.type, element.type) if include_native_metadata
                  else f"{element.type}の文字列")
    source_parts = [f"原本「{Path(source_name).name}」", *(section_path or base._section(element.locator))]
    base_sentence = "出所: " + " / ".join(source_parts) + f"\n{type_label}: 「{exact}」"
    if relation_texts:
        metadata_tail += "\n" + "。".join(relation_texts) + "。"
    metadata_tail += excel_values._excel_value_note(excel_metadata)
    # `visibility_reason` に平文ラベルの対応があれば、生の `visibility` 値の代わりにそれを出す
    # （`occlusion_lines` が可視性行を持つ場合は `state_texts` 側の可視性行を出さない）
    extension = element.extension
    if (element.type == "strike_text" and extension.get("visibility_reason") is None
            and "format_state" not in extension):
        extension = {**extension, "format_state": observation_vocab.whole_strike_state()}
    reason = extension.get("visibility_reason")
    occlusion_has_visibility = isinstance(reason, str) and reason in observation_vocab.VISIBILITY_REASON_LABELS
    state_texts = []
    if element.visibility != "visible" and not occlusion_has_visibility:
        state_texts.append(observation_vocab.say("visibility", label=element.visibility))
    if element.lifecycle != "active":
        state_texts.append(observation_vocab.say("lifecycle", value=element.lifecycle))
    state_line = "\n" + " / ".join(state_texts) if state_texts else ""
    occlusion_lines = (
        notes._occlusion_kv_lines(extension, notes._STATE_NOTE_MAX_CHARS - len(state_line), relation_lines)
        if include_native_metadata else [])
    if include_native_metadata and state_texts:
        metadata_tail += state_line
        state_tail += state_line
    if occlusion_lines:
        metadata_tail += "\n" + "\n".join(occlusion_lines)
        state_tail += "".join("\n" + line for line in occlusion_lines)
    semantic = base_sentence + metadata_tail
    return _PieceText(semantic, semantic, metadata_tail=metadata_tail, state_tail=state_tail)


def _append_shape_fill(
    text: _PieceText,
    element: evidence_ir.EvidenceElement,
    shape_fill_assets: list[dict[str, Any]],
) -> None:
    """画像塗りの asset の説明を本文に、画像へのリンクを markdown に足し、長文分割用に尾へも複製する。"""
    asset_count = len(shape_fill_assets)
    object_label = base._value_text(element.extension.get("name")) or base._value_text(element.locator.object_id) or element.type
    shape_fill_sentence = (
        f"\nこの要素「{object_label}」には内容未解釈の画像塗りassetが{asset_count}件存在し、"
        "各assetの原本bytesと参照先を保持している。"
    )
    text.semantic += shape_fill_sentence
    text.metadata_tail += shape_fill_sentence     # 長文分割後も先頭chunkのsemanticへ復元できるよう複製
    asset_markdown: list[str] = []
    for asset in shape_fill_assets:
        asset_index = asset["asset_index"]
        digest = asset["asset_sha256"]
        asset_markdown.extend([
            f"![{object_label}の画像塗りasset {asset_index}/{asset_count}（内容未解釈）]({asset['asset_href']})",
            f"画像塗りasset {asset_index}/{asset_count}のSHA-256: {digest}",
        ])
    asset_markdown_block = "\n\n" + "\n\n".join(asset_markdown)
    text.markdown += asset_markdown_block
    text.markdown_tail += asset_markdown_block    # 長文分割後も先頭chunkのmarkdownへ復元できるよう複製


def _object_metadata(
    element: evidence_ir.EvidenceElement,
    include_native_metadata: bool,
    shape_fill_assets: list[dict[str, Any]],
) -> dict:
    """片の出典に載せる要素の付随情報（空の値は載せない）と画像塗りの asset。"""
    object_metadata = {
        key: element.extension[key]
        for key in (
            "anchor_type", "z_order", "alpha", "name", "description", "asset_sha256", "media_part",
            "relationship_id", "pixel_size", "paint_order", "start_object_id", "end_object_id",
            "visibility_reason", "asset_extension", "image_name", "operator_index", "visual_currentness",
            "use_for_current_answer", "chart_part", "chart_texts", "chart_references",
            "host_part", "host_kind", "host_visibility", "host_lifecycle", "host_parts",
            "image_relationship_ids", "unresolved_image_relationship_ids", "external_image_relationship_ids",
            "image_references", "relationship_attribute", "target_mode", "external_target_sha256", "binding_status",
        )
        if element.extension.get(key) not in (None, "")
    } if include_native_metadata else {}
    if shape_fill_assets:
        object_metadata["assets"] = shape_fill_assets
    return object_metadata
