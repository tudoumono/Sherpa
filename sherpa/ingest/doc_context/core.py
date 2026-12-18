"""文脈の中間の形（Context IR）の版・上限・共用の正規表現と小道具。"""
from __future__ import annotations

import re
from typing import Any

from .. import evidence_ir


CONTEXT_IR_SCHEMA_VERSION = "context-ir-v1alpha2"
CONTEXT_ANALYZER_VERSION = "xlsx-context-rules-v9"
DOCX_CONTEXT_ANALYZER_VERSION = "docx-context-rules-v1"
PPTX_CONTEXT_ANALYZER_VERSION = "pptx-context-rules-v1"
PDF_CONTEXT_ANALYZER_VERSION = "pdf-context-rules-v1"
IDENTIFIER_ROLE_ANALYZER_VERSION = "identifier-role-rules-v1"
IDENTIFIER_METADATA_SCHEMA_VERSION = "identifier-metadata-v1"
IDENTIFIER_MAX_CHARS = 256
# ES の nested object 数と検索時の監査量を有界にする上限（値を変えると RAG signature/index contract が変わる）
IDENTIFIER_MAX_MENTIONS_PER_CHUNK = 128
_ID_RE = re.compile(r"^(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9_.:/-]{3,}$")
_NUMBER_RE = re.compile(r"^[+-]?\d+(?:[.,]\d+)?$")


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value)


def _row_column(cell: evidence_ir.EvidenceElement) -> tuple[int | None, int | None]:
    row = cell.locator.extension.get("row")
    column = cell.locator.extension.get("column")
    return (row if isinstance(row, int) else None, column if isinstance(column, int) else None)


def _span(cell: evidence_ir.EvidenceElement, name: str) -> int:
    value = cell.locator.extension.get(name, 1)
    return value if isinstance(value, int) and value > 0 else 1


def analyzer_version_for(source_type: str) -> str:
    """原本形式（旧 Office は OOXML 形式へ寄せた後の名前）に対応する Context の解析規則の版。"""
    return {
        "docx": DOCX_CONTEXT_ANALYZER_VERSION,
        "pptx": PPTX_CONTEXT_ANALYZER_VERSION,
        "pdf": PDF_CONTEXT_ANALYZER_VERSION,
    }.get(source_type, CONTEXT_ANALYZER_VERSION)
