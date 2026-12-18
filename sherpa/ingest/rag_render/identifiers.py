"""chunk に載せる識別子（業務 record key・識別子の出現）の metadata を作る。"""
from __future__ import annotations

from dataclasses import fields
from typing import Any

from .. import evidence_ir; from ..doc_context import model, core, id_mentions


_MENTION_FIELDS = tuple(f.name for f in fields(model.IdentifierMention))
_RECORD_KEY_FIELDS = tuple(f.name for f in fields(model.RecordKey))


def _plain_copy(value: Any) -> Any:
    """`asdict` が入れ子の dict・list・tuple にする複製と同じ（dataclass は含まない値だけに使う）。"""
    if isinstance(value, dict):
        return {key: _plain_copy(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_plain_copy(item) for item in value)
    return value


def _mention_dict(mention: model.IdentifierMention) -> dict[str, Any]:
    return {name: _plain_copy(getattr(mention, name)) for name in _MENTION_FIELDS}


def _identifier_metadata_fields(batch: model.IdentifierMentionBatch) -> dict[str, Any]:
    """識別子objectと完全性envelopeを同じpieceへ載せる。"""
    return {
        "identifier_mentions": [_mention_dict(mention) for mention in batch.mentions],
        "identifier_metadata_complete": batch.complete,
        "identifier_mention_count": batch.mention_count,
        "identifier_mention_overflow_count": batch.overflow_count,
        "identifier_mention_limit": core.IDENTIFIER_MAX_MENTIONS_PER_CHUNK,
    }


def _extract_identifier_metadata(
    value: Any,
    *,
    field_label: str,
    evidence_id: str,
    locator: evidence_ir.Locator | dict[str, Any],
    text_offset: int = 0,
    allow_record_identity: bool = False,
    match_start: int | None = None,
    match_end: int | None = None,
) -> dict[str, Any]:
    if isinstance(value, str) and not id_mentions.has_identifier_candidate(value):
        return _identifier_metadata_fields(id_mentions._NO_MENTIONS)
    return _identifier_metadata_fields(id_mentions.identifier_mentions_with_metadata(
        value,
        field_label=field_label,
        evidence_id=evidence_id,
        locator=locator,
        text_offset=text_offset,
        allow_record_identity=allow_record_identity,
        match_start=match_start,
        match_end=match_end,
    ))
