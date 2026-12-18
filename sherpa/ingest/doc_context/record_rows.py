"""表の 1 行から record（業務のキーと識別子）を作る。"""
from __future__ import annotations

from functools import lru_cache

from .. import evidence_ir
from ...canonical_json import stable_id
from . import core, model, id_mentions


_KEY_WORDS = ("id", "コード", "番号", "連番", "キー", "no", "ｎｏ")


@lru_cache(maxsize=4096)
def _keyword_score(label: str) -> int:
    normalized = label.casefold()
    return max((100 - index * 10 for index, word in enumerate(_KEY_WORDS) if word in normalized), default=0)


def _key_score(label: str, value: str, column: int) -> tuple[int, int]:
    id_bonus = 60 if core._ID_RE.fullmatch(value) else 0
    return _keyword_score(label) + id_bonus, -column


def _record_for(
    source_hash: str,
    region: model.ContextRegion,
    row: int,
    row_cells: list[evidence_ir.EvidenceElement],
    candidate_free: set[str] | None = None,
) -> model.ContextRecord:
    candidates: list[tuple[tuple[int, int], model.RecordKey]] = []
    identifiers: list[str] = []
    columns = [(core._row_column(cell)[1], cell) for cell in row_cells]
    columns.sort(key=lambda item: item[0] or 0)
    header_by_column = {column: " > ".join(path) for column, path in region.header_paths}
    for column, cell in columns:
        if column is None:
            continue
        value = core._text(cell.value)
        if not value:
            continue
        header = header_by_column.get(column, "")
        if core._ID_RE.fullmatch(value):
            identifiers.append(value)
        score = _key_score(header, value, column)
        if score[0] > 0:
            candidates.append((score, model.RecordKey(header or "識別子", value, cell.element_id)))
    candidates.sort(key=lambda item: item[0], reverse=True)
    keys: list[model.RecordKey] = []
    seen_values: set[str] = set()
    for _, key in candidates:
        if key.value in seen_values:
            continue
        seen_values.add(key.value)
        keys.append(key)
        if len(keys) == 2:
            break
    key_evidence_ids = {key.evidence_id for key in keys}
    mentions: list[model.IdentifierMention] = []
    mention_count = 0
    for column, cell in columns:
        if column is None:
            continue
        value = cell.value
        if isinstance(value, str) and not id_mentions.has_identifier_candidate(value):
            if candidate_free is not None:
                candidate_free.add(cell.element_id)
            continue
        batch = id_mentions.identifier_mentions_with_metadata(
            value,
            field_label=header_by_column.get(column, ""),
            evidence_id=cell.element_id,
            locator=cell.locator,
            allow_record_identity=cell.element_id in key_evidence_ids,
            max_mentions=max(0, core.IDENTIFIER_MAX_MENTIONS_PER_CHUNK - len(mentions)),
        )
        mention_count += batch.mention_count
        mentions.extend(batch.mentions)
        if candidate_free is not None and batch.mention_count == 0:
            candidate_free.add(cell.element_id)
    overflow_count = max(0, mention_count - len(mentions))
    record_id = stable_id("context-record", source_hash, region.region_id, row)
    return model.ContextRecord(
        record_id=record_id,
        region_id=region.region_id,
        row=row,
        keys=tuple(keys),
        identifiers=tuple(dict.fromkeys(identifiers)),
        identifier_mentions=tuple(mentions),
        confidence=region.confidence if keys else round(region.confidence * 0.7, 3),
        identifier_metadata_complete=overflow_count == 0,
        identifier_mention_count=mention_count,
        identifier_mention_overflow_count=overflow_count,
    )
