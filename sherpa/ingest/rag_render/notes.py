"""可視性・取り消し・覆い・接続など、要素の状態と関係を注記の行にする。"""
from __future__ import annotations

from typing import Any, Mapping

from .. import evidence_ir, observation_vocab
from . import base


# 全片へ付ける状態の行（改行を含む）の合計の上限。引用する値の長さはこの内側に収める。
_STATE_NOTE_MAX_CHARS = base.MAX_TEXT_SPAN_CHARS // 4
_STATE_QUOTE_MAX_CHARS = 80


def _quoted(value: str) -> str:
    """注記に引用する値。長いものは先頭 `_STATE_QUOTE_MAX_CHARS` 字と元の字数にする（全文は引用元の要素のチャンクにある）。"""
    if len(value) <= _STATE_QUOTE_MAX_CHARS:
        return value
    return f"{value[:_STATE_QUOTE_MAX_CHARS]}…（全{len(value)}字）"


def _occlusion_kv_lines(
    extension: dict[str, Any],
    budget: int = _STATE_NOTE_MAX_CHARS,
    relation_lines: list[Any] | None = None,
) -> list[str]:
    """`extension`（cell/element 共通のキー語彙）から可視性・廃止表現の key-value 行を作る。

    意味の断定はしない（`occluded_by`/`covered_by_text` の前面テキストをそのまま写す）。
    生の reason 文字列（`occluded_by_picture` 等）は `observation_vocab.VISIBILITY_REASON_LABELS` で平文へ写像し、rag.md には出さない。
    `relation_lines` は関係（覆い・接続）の行の元（`observation_vocab.relation_block` が行にする）で、固定の行の残りの字数に収め、
    `floating_anchors` の行より前に並べる。
    行は全片へ付けるので、各行を `"\n" + 行` として足した合計が `budget` に収まるようにする。
    可視性・取り消し線の行（固定の短い文）は必ず残す。重なり・関係・前面/背面図形の行は引用する値を `_quoted` で短くし、
    収まらない分の行は出さずに末尾の1行へ件数だけ書く。
    """
    lines: list[tuple[str, bool]] = []          # (行, 必ず残す行か)
    reason = extension.get("visibility_reason")
    label = observation_vocab.VISIBILITY_REASON_LABELS.get(reason) if isinstance(reason, str) else None
    if label:
        lines.append((observation_vocab.say("visibility", label=label), True))
    overlap_text = None
    for key in ("occluded_by", "covered_by_text"):
        candidate = extension.get(key)
        if isinstance(candidate, dict) and isinstance(candidate.get("text"), str) and candidate["text"]:
            overlap_text = candidate["text"]
            break
    if overlap_text:
        lines.append((observation_vocab.say("overlap_text", value=_quoted(overlap_text)), False))
    if observation_vocab.is_whole_strike(extension):
        lines.append((observation_vocab.say("strike_whole"), True))
    if relation_lines:
        fixed_cost = sum(1 + len(line) for line, fixed in lines if fixed)
        has_other = bool(
            any(not fixed for _line, fixed in lines)
            or any(isinstance(extension.get(key), list) and extension[key] for key in ("floating_anchors",)))
        reserve_other = 1 + len(_omitted_line(99)) if has_other else 0
        lines.extend((line, True) for line in observation_vocab.relation_block(
            relation_lines, budget - fixed_cost - reserve_other))
    floating_anchors = extension.get("floating_anchors")
    if isinstance(floating_anchors, list):
        for anchor in floating_anchors:
            if not isinstance(anchor, dict):
                continue
            value = anchor.get("text") or anchor.get("name")
            if not value:
                continue
            anchor_key = "anchor_behind" if anchor.get("behind_doc") else "anchor_front"
            lines.append((observation_vocab.say(anchor_key, value=_quoted(str(value))), False))
    optional = sum(1 for _line, fixed in lines if not fixed)
    used = sum(1 + len(line) for line, fixed in lines if fixed)
    total = used + sum(1 + len(line) for line, fixed in lines if not fixed)
    if total <= budget:
        return [line for line, _fixed in lines]
    reserve = 1 + len(_omitted_line(optional))
    kept: list[str] = []
    shown = 0
    for line, fixed in lines:
        if fixed:
            kept.append(line)
        elif used + 1 + len(line) + reserve <= budget:
            used += 1 + len(line)
            shown += 1
            kept.append(line)
    kept.append(_omitted_line(optional - shown))
    return kept


def _omitted_line(count: int) -> str:
    return observation_vocab.say("state_lines_omitted", count=count)


_REF_NAME_MAX = 40


def _object_ref(element: evidence_ir.EvidenceElement) -> str:
    """関係の相手を指す参照（名前・図形 ID・位置）。同名の対象が複数あっても ID と位置で区別できる。

    相手の本文は引用しない。名前が無ければ種別で呼ぶ。名前は `_REF_NAME_MAX` 字で切り、ID と位置は必ず残す。
    """
    locator = element.locator
    name = base._value_text(element.extension.get("name")).strip()
    if len(name) > _REF_NAME_MAX:
        name = name[:_REF_NAME_MAX] + "…"
    if element.type == "cell":
        label = f"セル{locator.cell_range}" if locator.cell_range else "セル"
    else:
        label = name or element.type
    parts: list[str] = []
    if element.type != "cell" and locator.object_id not in (None, ""):
        parts.append(f"図形 ID {locator.object_id}")
    if locator.sheet:
        range_text = f"のセル範囲 {locator.cell_range}" if locator.cell_range and element.type != "cell" else ""
        parts.append(f"シート「{locator.sheet}」{range_text}")
    elif locator.slide is not None:
        parts.append(f"スライド{locator.slide}")
    elif locator.page is not None:
        parts.append(f"ページ{locator.page}")
    return f"{label}（{'・'.join(parts)}）" if parts else label


def _relation_notes(
    ir: evidence_ir.EvidenceIR,
    elements: Mapping[str, evidence_ir.EvidenceElement],
) -> dict[str, list[str]]:
    """関係（覆い・接続）を両端の要素の行にする（要素 ID → 行）。関係は Evidence に 1 本のまま、描画だけが両側へ書く。"""
    def ref(element_id: str) -> str | None:
        element = elements.get(element_id)
        return _object_ref(element) if element is not None else None

    return observation_vocab.relation_note_lines(ir.relations, ref)
