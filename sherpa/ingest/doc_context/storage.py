"""Context IR をディスクへ保存し、今の Evidence と照合して読み戻す。"""
from __future__ import annotations

import hashlib
import json
from dataclasses import fields, is_dataclass
from pathlib import Path
from typing import Any

from ... import json_io
from .. import evidence_ir
from . import core, model


# ---- ディスクへの保存（`ir/{rel}.context.json`・派生側）----
# 設計: docs/design/rag.md「派生物」
def _source_type(ir: evidence_ir.EvidenceIR) -> str:
    return {"xls": "xlsx", "doc": "docx", "ppt": "pptx"}.get(ir.source.file_type, ir.source.file_type)


def _evidence_digest(ir: evidence_ir.EvidenceIR) -> str:
    """Evidence の要素 ID と値の要約（保存した Context が同じ Evidence から作られたかの照合用）。"""
    h = hashlib.sha256()
    for element in ir.elements:
        h.update(element.element_id.encode("utf-8"))
        h.update(b"\x00")
        h.update(core._text(element.value).encode("utf-8"))
        h.update(b"\x01")
    return "sha256:" + h.hexdigest()


def _current_key(ir: evidence_ir.EvidenceIR, source_name: str) -> dict[str, Any]:
    """保存した Context が今の Evidence・解析規則で作られたものかを決める鍵。1 つでも違えば作り直す。"""
    return {
        "schema_version": core.CONTEXT_IR_SCHEMA_VERSION,
        "analyzer_version": core.analyzer_version_for(_source_type(ir)),
        "identifier_role_analyzer_version": core.IDENTIFIER_ROLE_ANALYZER_VERSION,
        "identifier_metadata_schema_version": core.IDENTIFIER_METADATA_SCHEMA_VERSION,
        "identifier_max_mentions": core.IDENTIFIER_MAX_MENTIONS_PER_CHUNK,
        "source_hash": ir.source.content_hash,
        "source_name": Path(source_name).name,
        "evidence_digest": _evidence_digest(ir),
    }


def _context_from_payload(raw: dict[str, Any]) -> model.ContextIR:
    def mentions(items) -> tuple[model.IdentifierMention, ...]:
        return tuple(model.IdentifierMention(**item) for item in items)

    return model.ContextIR(
        schema_version=raw["schema_version"],
        analyzer_version=raw["analyzer_version"],
        source_hash=raw["source_hash"],
        source_name=raw["source_name"],
        document_titles=dict(raw["document_titles"]),
        regions=[model.ContextRegion(**{
            **item,
            "header_paths": tuple((int(column), tuple(path)) for column, path in item["header_paths"]),
            "section_path": tuple(item.get("section_path", ())),
            "label_columns": tuple(item.get("label_columns", ())),
        }) for item in raw["regions"]],
        records=[model.ContextRecord(**{
            **item,
            "keys": tuple(model.RecordKey(**key) for key in item["keys"]),
            "identifiers": tuple(item["identifiers"]),
            "identifier_mentions": mentions(item["identifier_mentions"]),
        }) for item in raw["records"]],
        related_records={key: tuple(value) for key, value in raw["related_records"].items()},
        element_sections={key: tuple(value) for key, value in raw["element_sections"].items()},
        element_identifier_mentions={
            key: mentions(value) for key, value in raw["element_identifier_mentions"].items()},
    )


_DATACLASS_FIELDS: dict[type, tuple[str, ...]] = {}


def _dataclass_payload(value: Any) -> dict[str, Any]:
    """dataclass を、`asdict` と同じキー順（フィールド順）の dict にする。入れ子は JSON 直列化器が辿る。"""
    cls = type(value)
    names = _DATACLASS_FIELDS.get(cls)
    if names is None:
        if not is_dataclass(value):
            raise TypeError(f"Object of type {cls.__name__} is not JSON serializable")
        names = _DATACLASS_FIELDS[cls] = tuple(f.name for f in fields(cls))
    return {name: getattr(value, name) for name in names}


_ENCODE_CONTEXT = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), default=_dataclass_payload).encode
_CONTEXT_BATCH = 512


def _json_parts(context: model.ContextIR, ir: evidence_ir.EvidenceIR):
    """`to_json_str` と同じ文字列を、フィールドごと・512 件ごとの断片で返す。"""
    yield '{"key":'
    yield _ENCODE_CONTEXT(_current_key(ir, context.source_name))
    yield ',"context":{'
    for index, field_info in enumerate(fields(model.ContextIR)):
        value = getattr(context, field_info.name)
        yield ("," if index else "") + _ENCODE_CONTEXT(field_info.name) + ":"
        if isinstance(value, list) and len(value) > _CONTEXT_BATCH:
            yield "["
            for start in range(0, len(value), _CONTEXT_BATCH):
                text = _ENCODE_CONTEXT(value[start:start + _CONTEXT_BATCH])
                yield ("," if start else "") + text[1:-1]
            yield "]"
        elif isinstance(value, dict) and len(value) > _CONTEXT_BATCH:
            yield "{"
            items = list(value.items())
            for start in range(0, len(items), _CONTEXT_BATCH):
                text = _ENCODE_CONTEXT(dict(items[start:start + _CONTEXT_BATCH]))
                yield ("," if start else "") + text[1:-1]
            yield "}"
        else:
            yield _ENCODE_CONTEXT(value)
    yield "}}\n"


def to_json_str(context: model.ContextIR, ir: evidence_ir.EvidenceIR) -> str:
    """Context IR を、作った元の Evidence を照合する鍵つきの JSON にする。"""
    return "".join(_json_parts(context, ir))


def to_gzip_bytes(context: model.ContextIR, ir: evidence_ir.EvidenceIR) -> bytes:
    """`write_json_atomic` が書くのと同じ gzip バイト列（別プロセスで直列化して親が書くとき用）。"""
    return json_io.gzip_text_bytes(_json_parts(context, ir))


def write_json_atomic(path: str | Path, context: model.ContextIR, ir: evidence_ir.EvidenceIR) -> Path:
    """Context IR を gzip で原子置換して書く（`evidence.json` と同じ書き方）。"""
    target = Path(path)
    json_io.write_bytes_atomic(target, to_gzip_bytes(context, ir))
    return target


def load_current(path: str | Path, ir: evidence_ir.EvidenceIR, *, source_name: str) -> model.ContextIR | None:
    """保存した Context IR を、今の Evidence・解析規則の鍵と一致するときだけ読む。無い・壊れている・鍵が違うときは None（呼び出し側が作り直す）。"""
    try:
        payload = json.loads(json_io.read_text_maybe_gzip(path))
        if payload["key"] != _current_key(ir, source_name):
            return None
        return _context_from_payload(payload["context"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
