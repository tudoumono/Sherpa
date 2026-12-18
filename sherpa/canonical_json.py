"""値を決まった形の JSON 文字列にする（依存を持たない末端モジュール）。"""
from __future__ import annotations

import hashlib
import json
from typing import Any


def canonical_json(value: Any) -> str:
    """鍵を並べ替え・区切りの空白を詰め・ASCII に逃がさない JSON 文字列を返す（hash・ID の材料と記録に使う）。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def stable_id(prefix: str, *parts: Any) -> str:
    """`prefix:` に、parts を canonical_json にした SHA-256 の先頭 24 文字を付けた ID を返す。"""
    digest = hashlib.sha256(canonical_json(parts).encode("utf-8")).hexdigest()[:24]
    return f"{prefix}:{digest}"
