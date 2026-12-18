"""OCR の読む順の加点。同じ段（スキャン 200・貼られた画像 100）の中で、「優先」のフォルダと新しい文書を先に読む。

加点は仕事を積むとき（`ocr_jobs.enqueue_manifest_jobs` の ``priority_bonus``）に文書ごとに 1 回だけ足す。
route manifest（内容のハッシュを持つ）には入れない。最大でも 80 なので、貼られた画像（最大 180）が
スキャン（最小 200）を追い越すことはない。
設計: docs/proposals/2026-12-02-OCRの対象を人の指定なしで決める.md（E4）
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from .. import path_rules

PRIORITY_FOLDER_BONUS = 50
_DAY_NS = 86_400 * 1_000_000_000
# 原本の更新が（日数以内, 加点）。新しいほど大きい。
_FRESHNESS_BONUS = ((90, 30), (365, 20), (3 * 365, 10))


@dataclass(frozen=True)
class WorldContext:
    """資料フォルダ 1 つぶんの、加点の材料（「優先」のフォルダの規則と、取り込みの明細 rel→[mtime_ns, ctime_ns, size]）。"""

    rules: Any = path_rules.EMPTY
    last_manifest: dict = field(default_factory=dict)


def context_for(world: str) -> WorldContext:
    """資料フォルダの加点の材料を引く。refresh run の開始時に 1 回だけ呼ぶ。"""
    from .. import store

    row = store.get_world(world) or {}
    return WorldContext(rules=path_rules.rules_for(world), last_manifest=row.get("last_manifest") or {})


def bonus(context: WorldContext, source_rel_path: str, *, now_ns: int | None = None) -> int:
    """文書 1 つの加点。「優先」のフォルダの下なら +50、原本の更新が 90 日以内 +30・1 年以内 +20・3 年以内 +10。"""
    total = PRIORITY_FOLDER_BONUS if context.rules.priority(source_rel_path) else 0
    entry = context.last_manifest.get(source_rel_path)
    if isinstance(entry, (list, tuple)) and entry and isinstance(entry[0], int) and not isinstance(entry[0], bool):
        age_days = ((time.time_ns() if now_ns is None else now_ns) - entry[0]) / _DAY_NS
        for limit, points in _FRESHNESS_BONUS:
            if age_days <= limit:
                total += points
                break
    return total
