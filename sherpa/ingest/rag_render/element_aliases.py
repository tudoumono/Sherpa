"""Word の浮動テキストボックス・PowerPoint の図形・PDF の文字の重複表現を 1 つの record へ束ねる。"""
from __future__ import annotations

import re
from collections import Counter, defaultdict

from .. import evidence_ir
from . import base


_STATED_OPEN_ANY_RE = re.compile(r"【(?:非表示・取り消し線|取り消し線|非表示)(?:（続き）)?：")


def _without_state_brackets(text: str) -> str:
    """状態の括り（`【取り消し線：…】`・`【非表示：…】`・`【非表示・取り消し線：…】`と続きの表記）を外した文字。括りの無い文字はそのまま。"""
    if "【" not in text:
        return text
    out: list[str] = []
    pos = 0
    while (m := _STATED_OPEN_ANY_RE.search(text, pos)) is not None:
        out.append(text[pos:m.start()])
        close = text.find("】", m.end())
        out.append(text[m.end():] if close < 0 else text[m.end():close])
        pos = len(text) if close < 0 else close + 1
    out.append(text[pos:])
    return "".join(out)


def _textbox_comparison_text(text: str) -> str:
    """textbox の文字を比べるための形。状態の括りと、改行・空白（全角を含む）を除く（段落のつなぎ方の違いを吸収する）。"""
    return "".join(_without_state_brackets(text).split())


def _docx_textbox_aliases(
    elements: dict[str, evidence_ir.EvidenceElement],
) -> tuple[dict[str, list[evidence_ir.EvidenceElement]], set[str]]:
    """同一浮動textboxのDocument IR/VML多重表現を、1recordへ束ねる。

    同じ原本の図形だと確かめられたものだけを束ねる。確かめる根拠は、Document IRのtextboxが持つ囲む図形の原本ID
    （`document_ir_source_map.object_ids`＝docPr/@id・VMLのshape@id。`mc:AlternateContent`ならChoice/Fallback全体）と、
    浮動textbox・VMLの原本IDの一致。同じ部品で、状態の括りと改行・空白を除いた文字が同じで、各候補が1個のときに限る。
    IDを持たない・一致しない・候補が複数のとき、同じ候補を複数の子が名乗るときは束ねず、どれも別の原本要素として残す
    （文字列の一致だけでは束ねない）。比べるための正規化と、表示に残す本文の選び方は別: 括り・関連付けの事実を持つ側、
    または直接読む側が改行・空白を失っている（原文と一致しない）ときは、段落の区切りを保つDocument IR側を本文に残す。
    本文の無い段落に置いたtextbox（`parent_id`が無い）も同じ条件で束ねる。
    束ねた後は、本文に残さない側の幾何（位置・ID・名前）を引用先として付ける。原文が一致するときは、幾何・assetを持つVMLを最優先にする。
    ホスト段落は本文として別の原本要素なので、子textboxと同文でも束ねない。
    """
    candidates: dict[tuple[str, str, str], list[evidence_ir.EvidenceElement]] = defaultdict(list)
    for element in elements.values():
        text = _textbox_comparison_text(base._value_text(element.value))
        if text and element.type in {"floating_textbox", "vml_shape"} and element.locator.object_id is not None:
            candidates[(element.type, element.locator.part, text)].append(element)

    # ① 子ごとに、同じ原本の図形と確かめられる直接読む側の候補を集める
    matches: dict[str, tuple[list[evidence_ir.EvidenceElement], list[evidence_ir.EvidenceElement]]] = {}
    for child in elements.values():
        shown = base._value_text(child.value)
        if not shown or child.type != "textbox":
            continue
        source_map = child.locator.extension.get("document_ir_source_map")
        ids = {str(i) for i in source_map.get("object_ids", [])} if isinstance(source_map, dict) else set()
        if not ids:
            continue
        text = _textbox_comparison_text(shown)

        def same_object(kind: str) -> list[evidence_ir.EvidenceElement]:
            return [item for item in candidates.get((kind, child.locator.part, text), [])
                    if str(item.locator.object_id) in ids]

        floating, vml = same_object("floating_textbox"), same_object("vml_shape")
        if len(floating) <= 1 and len(vml) <= 1 and (floating or vml):
            matches[child.element_id] = (floating, vml)
    # ② 同じ直接読む側の図形を複数の子が名乗るときは、どれと同じ図形か決められないので、どれも束ねない
    claims = Counter(item.element_id for floating, vml in matches.values() for item in (*floating, *vml))

    aliases: dict[str, list[evidence_ir.EvidenceElement]] = defaultdict(list)
    suppressed: set[str] = set()
    for child_id, (floating, vml) in matches.items():
        if any(claims[item.element_id] > 1 for item in (*floating, *vml)):
            continue
        child = elements[child_id]
        shown = base._value_text(child.value)
        natives = [*floating, *vml]
        # 状態（括り・関連付けの事実）を持つ側、または直接読む側が段落の区切りを失っている側を本文に残す
        if (_without_state_brackets(shown) != shown or child.extension.get("floating_anchors")
                or any(base._value_text(item.value) != shown for item in natives)):
            primary, others = child, natives
        else:
            primary = vml[0] if vml else floating[0]
            others = [child, *floating]
        for alias in others:
            if alias.element_id == primary.element_id:
                continue
            aliases[primary.element_id].append(alias)
            suppressed.add(alias.element_id)
    return dict(aliases), suppressed


def _pptx_object_aliases(
    elements: dict[str, evidence_ir.EvidenceElement],
) -> tuple[dict[str, list[evidence_ir.EvidenceElement]], set[str]]:
    """Document IR由来shapeとnative DrawingML objectを、スライドと原本の図形ID（cNvPr/@id）で1つのRAG recordへ束ねる。

    同じスライドに同じ図形IDが複数あるときは、どれが対応するか決められないので束ねない（元の図形を残す）。
    """
    slide_ids = {
        element.element_id
        for element in elements.values()
        if element.type == "slide"
    }
    children: dict[str, list[evidence_ir.EvidenceElement]] = defaultdict(list)
    native_by_shape: dict[tuple[int, int], list[evidence_ir.EvidenceElement]] = defaultdict(list)
    adapted: list[tuple[evidence_ir.EvidenceElement, int]] = []
    for element in elements.values():
        if element.parent_id:
            children[element.parent_id].append(element)
        source_map = element.locator.extension.get("document_ir_source_map", {})
        if element.extension.get("origin") == "document-ir-v2-adapter" and element.type == "shape":
            shape_id = source_map.get("shape_id") if isinstance(source_map, dict) else None
            if isinstance(shape_id, int):
                adapted.append((element, shape_id))
            continue
        object_id = element.locator.object_id
        if (element.parent_id in slide_ids and element.locator.slide is not None
                and isinstance(object_id, int)):
            native_by_shape[(element.locator.slide, object_id)].append(element)

    aliases: dict[str, list[evidence_ir.EvidenceElement]] = defaultdict(list)
    suppressed: set[str] = set()
    for alias, shape_id in adapted:
        slide = alias.locator.slide
        if not isinstance(slide, int):
            continue
        candidates = native_by_shape.get((slide, shape_id), [])
        if len(candidates) != 1:
            continue
        native = candidates[0]
        target = native
        if native.type in {"table", "group"}:
            # 束ね先は実際に RAG レコードとして出力される要素（本文を持つ要素）に限る。
            # 入れ子の group など `_CONTAINER_TYPES` と空セルは出力されず、alias の引用が消えて `element_coverage_missing` になる。
            candidates = [
                item for item in children.get(native.element_id, [])
                if item.type not in base._CONTAINER_TYPES and base._value_text(item.value)
            ]
            if not candidates:
                # 束ね先が container のままだと `_non_table_records` が除外し、alias の引用が出なくなる。
                # 束ね先が出力されないときは抑制せず、元の要素をそのまま残す。
                continue
            target = min(candidates, key=lambda item: item.order)
        aliases[target.element_id].append(alias)
        suppressed.add(alias.element_id)
    return dict(aliases), suppressed


def _pdf_object_aliases(
    elements: dict[str, evidence_ir.EvidenceElement],
) -> tuple[dict[str, list[evidence_ir.EvidenceElement]], set[str]]:
    """集約textは監査用に残し、位置付き文字/cellがあるpageではRAG本文の重複だけ抑える。"""
    granular: dict[int, list[evidence_ir.EvidenceElement]] = defaultdict(list)
    for element in elements.values():
        if (element.locator.page is not None and element.type in {"positioned_text", "cell"}
                and base._value_text(element.value).strip()):
            granular[element.locator.page].append(element)
    aliases: dict[str, list[evidence_ir.EvidenceElement]] = defaultdict(list)
    suppressed: set[str] = set()
    for element in elements.values():
        page = element.locator.page
        if (element.type != "text_object" or element.extension.get("aggregate") is not True
                or page not in granular):
            continue
        primary = min(granular[page], key=lambda item: item.order)
        aliases[primary.element_id].append(element)
        suppressed.add(element.element_id)
    return dict(aliases), suppressed


def _element_aliases(
    ir: evidence_ir.EvidenceIR,
    elements: dict[str, evidence_ir.EvidenceElement],
) -> tuple[dict[str, list[evidence_ir.EvidenceElement]], set[str]]:
    if ir.source.file_type == "docx":
        return _docx_textbox_aliases(elements)
    if ir.source.file_type == "pptx":
        return _pptx_object_aliases(elements)
    if ir.source.file_type == "pdf":
        return _pdf_object_aliases(elements)
    return {}, set()
