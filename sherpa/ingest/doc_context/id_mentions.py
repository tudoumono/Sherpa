"""本文から識別子の出現を取り出し、根拠付きの役割を付ける。"""
from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

from .. import evidence_ir
from . import core, model


_IDENTIFIER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9Ａ-Ｚａ-ｚ０-９_＿])"
    r"(?:[A-Za-z0-9Ａ-Ｚａ-ｚ０-９]"
    r"[A-Za-z0-9Ａ-Ｚａ-ｚ０-９_.:/\-．／－：＿]{1,}"
    r"[A-Za-z0-9Ａ-Ｚａ-ｚ０-９])"
    r"(?![A-Za-z0-9Ａ-Ｚａ-ｚ０-９_＿])"
)
# 守ること: 候補の字種は `_IDENTIFIER_TOKEN_RE` の字種（半角・全角の英数字と記号）に限る。字種を足したら下の 3 つも合わせる
_LETTER_RE = re.compile(r"[A-Za-zＡ-Ｚａ-ｚ]")
_DIGIT_RE = re.compile(r"[0-9０-９]")
_SEPARATOR_RE = re.compile(r"[_\-/:]")
_REFERENCE_LABEL_MARKERS = (
    "呼び出し先", "呼出先", "真遷移先", "偽遷移先", "遷移先", "遷移元", "発生段落", "参照先", "参照元",
    "リンク先", "接続先", "転送先", "依存先", "参照", "親id", "子id", "関連id",
)
_INLINE_REFERENCE_MARKER_RE = re.compile(
    r"(?:^|[\s、,;\uff1b。．.!?！？(\[【])"
    r"(?P<marker>真遷移先|偽遷移先|遷移先|発生段落|参照先|参照|呼び出し先|呼出先|真|偽)"
    r"\s*[:：=＝]\s*",
)
_IDENTITY_LABEL_RE = re.compile(
    r"^(?:段落|処理|エラー|画面|項目|レコード|テーブル|機能|業務|手続|帳票|api|ジョブ|バッチ|メッセージ|トランザクション)"
    r"(?:id|識別子)$"
)


def normalize_identifier_candidate(value: str) -> str:
    """識別子候補検索用だけに NFKC/casefold する（原値の支持判定には使わない）。"""
    return unicodedata.normalize("NFKC", value).casefold()


def _identifier_locator(locator: evidence_ir.Locator) -> dict[str, Any]:
    """extension 全体を複製せず、原本へ戻るための決定的 locator だけを保持する。"""
    out: dict[str, Any] = {"part": locator.part}
    for key in ("sheet", "slide", "page", "cell_range", "object_id", "bbox"):
        value = getattr(locator, key)
        if value is not None:
            out[key] = value
    return out


def _inline_reference_marker(text_before: str) -> str | None:
    """有界な inline 参照 list の明示 marker を返す。"""
    for match in reversed(list(_INLINE_REFERENCE_MARKER_RE.finditer(text_before))):
        tail = text_before[match.end():]
        if not tail:
            return match.group("marker")
        cursor = 0
        candidate_count = 0
        valid = True
        for candidate in _IDENTIFIER_TOKEN_RE.finditer(tail):
            if re.fullmatch(r"[\s,，、]*", tail[cursor:candidate.start()]) is None:
                valid = False
                break
            candidate_count += 1
            cursor = candidate.end()
        if (
            valid
            and candidate_count > 0
            and re.fullmatch(r"[\s,，、]*", tail[cursor:]) is not None
        ):
            return match.group("marker")
    return None


def _identifier_role(field_label: str, text_before: str, *, allow_record_identity: bool) -> tuple[str, str]:
    normalized_label = normalize_identifier_candidate(field_label).strip()
    compact_label = re.sub(r"\s+", "", normalized_label)
    for marker in _REFERENCE_LABEL_MARKERS:
        if marker in compact_label:
            return "reference", f"{core.IDENTIFIER_ROLE_ANALYZER_VERSION}:field_reference:{marker}"

    # 直前の明示 marker は、周囲の identity field label より強い根拠
    inline_marker = _inline_reference_marker(text_before)
    if inline_marker is not None:
        return "reference", f"{core.IDENTIFIER_ROLE_ANALYZER_VERSION}:inline_reference_marker:{inline_marker}"

    leaf_label = re.split(r"\s*>\s*|[/／・]", normalized_label)[-1].strip()
    leaf_label = re.sub(r"\s+", "", leaf_label)
    identity_label = leaf_label in {"id", "識別子"} or _IDENTITY_LABEL_RE.fullmatch(leaf_label)
    if identity_label and allow_record_identity:
        return "record_identity", f"{core.IDENTIFIER_ROLE_ANALYZER_VERSION}:record_key_identity:{leaf_label}"

    if identity_label:
        return "unclassified", f"{core.IDENTIFIER_ROLE_ANALYZER_VERSION}:identity_label_not_record_key"
    if not normalized_label:
        return "unclassified", f"{core.IDENTIFIER_ROLE_ANALYZER_VERSION}:missing_field_label"
    return "unclassified", f"{core.IDENTIFIER_ROLE_ANALYZER_VERSION}:unsupported_field_label"


_NO_MENTIONS = model.IdentifierMentionBatch(mentions=(), mention_count=0, overflow_count=0)


def has_identifier_candidate(text: str) -> bool:
    """識別子の候補（英字を含む照合語）が 1 つでもあるか。無ければ `identifier_mentions_with_metadata` は何も返さない。"""
    for match in _IDENTIFIER_TOKEN_RE.finditer(text):
        if _LETTER_RE.search(match.group(0)) is not None:
            return True
    return False


def identifier_mentions_with_metadata(
    value: Any,
    *,
    field_label: str,
    evidence_id: str,
    locator: evidence_ir.Locator | dict[str, Any],
    text_offset: int = 0,
    allow_record_identity: bool = False,
    match_start: int | None = None,
    match_end: int | None = None,
    max_mentions: int = core.IDENTIFIER_MAX_MENTIONS_PER_CHUNK,
) -> model.IdentifierMentionBatch:
    """原値文字列から識別子候補を抽出し、明示根拠だけで役割を付ける。

    数字も separator も無い通常の英単語は候補にしない。候補数は最後まで数え、保持するのは ``max_mentions`` 件まで。
    ``match_start``/``match_end`` を指定しても token 照合は原値全体で行い、候補の開始位置で対象 chunk を決める。
    """
    if isinstance(max_mentions, bool) or not isinstance(max_mentions, int) or max_mentions < 0:
        raise ValueError("max_mentions must be a non-negative integer")
    # `_text` の strip は原値内の offset をずらすため、原値文字列をそのまま使う
    text = value if isinstance(value, str) else ("" if value is None else str(value))
    range_start = 0 if match_start is None else max(0, match_start)
    range_end = len(text) if match_end is None else min(len(text), max(range_start, match_end))
    compact_locator: dict[str, Any] | None = locator if isinstance(locator, dict) else None
    mentions: list[model.IdentifierMention] = []
    mention_count = 0
    for match in _IDENTIFIER_TOKEN_RE.finditer(text):
        if match.start() < range_start or match.start() >= range_end:
            continue
        candidate = match.group(0)
        if len(candidate) > core.IDENTIFIER_MAX_CHARS:
            continue
        if _LETTER_RE.search(candidate) is None:
            continue
        normalized_candidate = normalize_identifier_candidate(candidate)
        if _DIGIT_RE.search(candidate) is None and _SEPARATOR_RE.search(normalized_candidate) is None:
            continue
        mention_count += 1
        if len(mentions) >= max_mentions:
            continue
        if "/" in normalized_candidate:
            # slash は識別子内部文字と列挙 separator を区別できないため identity にしない
            role = "unclassified"
            role_basis = f"{core.IDENTIFIER_ROLE_ANALYZER_VERSION}:ambiguous_slash_compound"
        else:
            role, role_basis = _identifier_role(
                field_label, text[:match.start()], allow_record_identity=allow_record_identity,
            )
        if compact_locator is None:
            compact_locator = _identifier_locator(locator)
        mentions.append(model.IdentifierMention(
            value=candidate,
            normalized_value=normalized_candidate,
            role=role,
            role_basis=role_basis,
            field_label=field_label,
            evidence_id=evidence_id,
            locator=dict(compact_locator),
            text_span={"start": text_offset + match.start(), "end": text_offset + match.end()},
        ))
    if not mention_count:
        return _NO_MENTIONS
    return model.IdentifierMentionBatch(
        mentions=tuple(mentions),
        mention_count=mention_count,
        overflow_count=max(0, mention_count - len(mentions)),
    )


def identifier_mentions(
    value: Any,
    *,
    field_label: str,
    evidence_id: str,
    locator: evidence_ir.Locator | dict[str, Any],
    text_offset: int = 0,
    allow_record_identity: bool = False,
) -> tuple[model.IdentifierMention, ...]:
    """互換用の有界 tuple API。完全性が必要な索引生成は metadata API を使う。"""
    return identifier_mentions_with_metadata(
        value,
        field_label=field_label,
        evidence_id=evidence_id,
        locator=locator,
        text_offset=text_offset,
        allow_record_identity=allow_record_identity,
    ).mentions


def _dedupe_identifier_mentions(items: list[model.IdentifierMention]) -> tuple[model.IdentifierMention, ...]:
    seen: set[str] = set()
    unique: list[model.IdentifierMention] = []
    for item in items:
        key = json.dumps({
            "value": item.value,
            "normalized_value": item.normalized_value,
            "role": item.role,
            "role_basis": item.role_basis,
            "field_label": item.field_label,
            "evidence_id": item.evidence_id,
            "locator": item.locator,
            "text_span": item.text_span,
        }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return tuple(unique)
