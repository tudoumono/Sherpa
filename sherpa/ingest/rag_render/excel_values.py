"""Excel のセルの値の内訳（生の値・式・表示の値）を本文と注記へ出す。"""
from __future__ import annotations

from typing import Any

from .. import evidence_ir
from . import base


_EXCEL_VALUE_KEYS = (
    "raw_value", "typed_value", "formula", "cached_value", "calculation_status", "style_id",
    "number_format", "display_value", "display_source", "display_status", "display_reason",
)


def _excel_value_metadata(cell: evidence_ir.EvidenceElement) -> dict[str, Any] | None:
    extension = cell.extension
    for key in _EXCEL_VALUE_KEYS:
        if key in extension:
            return {key: extension.get(key) for key in _EXCEL_VALUE_KEYS}
    return None


_UNSET: Any = object()


def _cell_render_text(cell: evidence_ir.EvidenceElement, metadata: Any = _UNSET) -> str:
    if metadata is _UNSET:
        metadata = _excel_value_metadata(cell)
    if metadata is not None and metadata.get("display_status") in {"rendered", "supported"}:
        display = metadata.get("display_value")
        if display is not None:
            return base._value_text(display)
    return base._value_text(cell.value)


def _excel_value_note(metadata: dict[str, Any] | None, material: bool | None = None) -> str:
    """material な Excel メタデータを改行区切りの key-value 行として返す（呼び出し側は `+=` 直結）。

    非空時は先頭に `\n` を含める。material でなければ `""`。`material` は `_excel_value_is_material` の結果が分かっていれば渡す。
    """
    if metadata is None or not (_excel_value_is_material(metadata) if material is None else material):
        return ""
    raw = base._value_text(metadata.get("raw_value"))
    display = base._value_text(metadata.get("display_value"))
    number_format = base._value_text(metadata.get("number_format"))
    formula = base._value_text(metadata.get("formula"))
    status = base._value_text(metadata.get("display_status"))
    reason = base._value_text(metadata.get("display_reason"))
    lines = [f"Excel原値: 「{raw}」", f"Excel書式: 「{number_format}」", f"Excel表示状態: {status}"]
    if display:
        lines.append(f"Excel表示値: 「{display}」")
    if formula:
        lines.append(f"Excel数式: 「{formula}」")
    if reason:
        lines.append(f"Excel表示理由: {reason}")
    return "\n" + "\n".join(lines)


def _excel_value_is_material(metadata: dict[str, Any]) -> bool:
    if metadata.get("formula") is not None or metadata.get("display_status") == "unsupported":
        return True
    if base._value_text(metadata.get("number_format")).casefold() != "general":
        return True
    display = base._value_text(metadata.get("display_value"))
    return bool(display and display != base._value_text(metadata.get("raw_value")))
