"""RAG 用の描画で共有する版の定数・上限・結果の型と、値の文字化・ID・位置の圧縮の小さな部品。"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from .. import evidence_ir; from ..doc_context import model


RAG_RENDERER_VERSION = "evidence-rag-renderer-v1alpha16"
RAG_CHUNKER_VERSION = "evidence-rag-chunker-v1alpha16"
# 関係の文に書く対象の名前の上限（字）。超えた分は対象の要素の本文に全文がある旨を明記する。
_RELATION_TARGET_NAME_MAX = 2000
MAX_GROUP_CHARS = 1800
MAX_TEXT_SPAN_CHARS = 1200
_BREAK_CHARS = frozenset({"\n", "。", "！", "？", ";", "；"})
_STATED_OPEN_RE = re.compile(r"【(非表示・取り消し線|取り消し線|非表示)：")
_CONTAINER_TYPES = frozenset({"sheet", "slide", "page", "table", "group"})


@dataclass(frozen=True)
class RenderedEvidence:
    markdown: str
    chunks: list[dict]
    coverage_summary: dict[str, int]
    context: model.ContextIR | None = None


_COMPACT_JSON = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode
_SORTED_JSON = json.JSONEncoder(ensure_ascii=False, sort_keys=True).encode


def _stable_id(prefix: str, *parts: Any) -> str:
    raw = _COMPACT_JSON(parts)
    return f"{prefix}:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _value_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    kind = type(value)
    if kind is int:
        return int.__repr__(value)
    if kind is float and value - value == 0:             # 有限の実数は json と同じ repr
        return float.__repr__(value)
    return _COMPACT_JSON(value)


def _section(locator: evidence_ir.Locator) -> list[str]:
    if locator.sheet:
        return [f"シート「{locator.sheet}」"]
    if locator.slide is not None:
        return [f"スライド{locator.slide}"]
    if locator.page is not None:
        return [f"ページ{locator.page}"]
    return [f"文書part「{locator.part}」"]


def _compact_locator(locator: evidence_ir.Locator) -> dict:
    """citationに必要な原本位置だけを残し、cellごとの巨大extension複製を避ける。"""
    out: dict[str, Any] = {}
    if not locator.sheet:
        out["part"] = locator.part
    for key in ("page", "slide", "sheet", "cell_range", "object_id", "bbox"):
        value = getattr(locator, key)
        if value is not None:
            out[key] = value
    source_map = locator.extension.get("document_ir_source_map")
    if isinstance(source_map, dict):
        kept = {
            key: source_map[key]
            for key in (
                "paragraph_index", "table_index", "cell_paragraph_index", "level", "note_id", "comment_id",
                "author", "date", "target",
            )
            if key in source_map
        }
        if kept:
            out["source_map"] = kept
    grid = {
        key: locator.extension[key]
        for key in ("row", "column", "row_span", "column_span")
        if key in locator.extension
    }
    if grid:
        out["grid"] = grid
    return out


def _compact_cell_locator(locator: evidence_ir.Locator) -> dict:
    """cell citationはchunk-levelのsheet/region文脈を参照し、セル範囲だけを繰り返す。"""
    return {"cell_range": locator.cell_range} if locator.cell_range else _compact_locator(locator)


def _cell_row_column(element: evidence_ir.EvidenceElement) -> tuple[int | None, int | None]:
    extension = element.locator.extension
    row = extension.get("row")
    column = extension.get("column")
    return (row if isinstance(row, int) else None, column if isinstance(column, int) else None)
