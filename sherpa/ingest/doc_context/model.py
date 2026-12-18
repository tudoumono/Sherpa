"""文脈の中間の形（Context IR）の型。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import core


@dataclass(frozen=True)
class RecordKey:
    label: str
    value: str
    evidence_id: str


@dataclass(frozen=True)
class IdentifierMention:
    """原本上の識別子出現と、その根拠付き役割。

    ``value`` は原値のまま。``normalized_value`` は候補検索専用で、回答支持の完全一致判定には使わない。
    明示的な field label や inline marker のない出現は ``unclassified`` とする。
    """

    value: str
    normalized_value: str
    role: str
    role_basis: str
    field_label: str
    evidence_id: str
    locator: dict[str, Any]
    text_span: dict[str, int]


@dataclass(frozen=True)
class IdentifierMentionBatch:
    """有界に保持した識別子出現と、保持しなかった件数を分けて持つ。"""

    mentions: tuple[IdentifierMention, ...]
    mention_count: int
    overflow_count: int

    @property
    def complete(self) -> bool:
        return self.overflow_count == 0


@dataclass(frozen=True)
class ContextRecord:
    record_id: str
    region_id: str
    row: int
    keys: tuple[RecordKey, ...]
    identifiers: tuple[str, ...]
    identifier_mentions: tuple[IdentifierMention, ...]
    confidence: float
    identifier_metadata_complete: bool = True
    identifier_mention_count: int = 0
    identifier_mention_overflow_count: int = 0
    identifier_mention_limit: int = core.IDENTIFIER_MAX_MENTIONS_PER_CHUNK


@dataclass(frozen=True)
class ContextRegion:
    region_id: str
    table_id: str
    sheet: str | None
    start_column: int
    end_column: int
    start_row: int
    end_row: int
    title: str | None
    header_row: int | None
    header_paths: tuple[tuple[int, tuple[str, ...]], ...]
    mode: str
    confidence: float
    part: str | None = None
    table_object_id: str | int | None = None
    section_path: tuple[str, ...] = ()
    slide: int | None = None
    page: int | None = None
    label_columns: tuple[int, ...] = ()

    def header_for(self, column: int) -> tuple[str, ...]:
        mapping = self.__dict__.get("_header_map")
        if mapping is None:
            mapping = dict(self.header_paths)
            object.__setattr__(self, "_header_map", mapping)
        return mapping.get(column, ())


@dataclass
class ContextIR:
    schema_version: str
    analyzer_version: str
    source_hash: str
    source_name: str
    document_titles: dict[str, str] = field(default_factory=dict)
    regions: list[ContextRegion] = field(default_factory=list)
    records: list[ContextRecord] = field(default_factory=list)
    related_records: dict[str, tuple[str, ...]] = field(default_factory=dict)
    element_sections: dict[str, tuple[str, ...]] = field(default_factory=dict)
    element_identifier_mentions: dict[str, tuple[IdentifierMention, ...]] = field(default_factory=dict)
