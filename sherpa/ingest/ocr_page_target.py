"""PDF の 1 ページから、公開中の振り分けの一覧（`{rel}.ocr_route.json`）の「選ばれた入力」を引く。
設計: docs/design/rag.md「OCR（非同期・隔離ワーカー）」
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import evidence_ir, ocr_router

FOUND = "found"
NO_TARGET = "no_target"
ROUTE_MISSING = "route_missing"
ROUTE_OUTDATED = "route_outdated"
ROUTE_UNREADABLE = "route_unreadable"


@dataclass(frozen=True)
class PageTarget:
    """引いた結果。`status` が FOUND のときだけ `decisions`（そのページの選ばれた入力・1 件以上）を持つ。"""
    status: str
    manifest: ocr_router.OCRRouteManifest | None = None
    decisions: tuple[ocr_router.OCRRouteDecision, ...] = ()


def page_target_in(ir_root: str | Path, source_rel_path: str, page: int) -> PageTarget:
    """公開中の ir 層 `ir_root` の一覧から、`page`（物理・1 始まり）の選ばれた入力を返す。

    守ること: 秘匿名・除外・範囲は呼ぶ前に確かめる（ここでは見ない）。
    """
    # ① 一覧と証跡を読む ② 版を確かめる ③ 選ばれた決定のうち detail.page が合うものを返す
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise ValueError("page must be a positive physical page number")
    parts = PurePosixPath(ocr_router._safe_relative(source_rel_path)).parts
    root = Path(ir_root)
    route_path = root.joinpath(*parts[:-1], parts[-1] + ".ocr_route.json")
    evidence_path = root.joinpath(*parts[:-1], parts[-1] + ".evidence.json")
    if route_path.is_symlink() or not route_path.is_file():
        return PageTarget(ROUTE_MISSING)
    try:
        raw = route_path.read_text(encoding="utf-8")
        if json.loads(raw).get("router_profile") != ocr_router.OCR_ROUTER_PROFILE:
            return PageTarget(ROUTE_OUTDATED)
        if evidence_path.is_symlink():
            return PageTarget(ROUTE_UNREADABLE)
        manifest = ocr_router.from_json_str(raw, ir=evidence_ir.read_json_file(evidence_path))
    except (OSError, UnicodeError, ValueError, AttributeError):
        return PageTarget(ROUTE_UNREADABLE)
    decisions = tuple(
        item for item in manifest.decisions
        if item.status == "selected" and (item.detail or {}).get("page") == page
    )
    return PageTarget(FOUND if decisions else NO_TARGET, manifest, decisions)


def page_target(world: str, source_rel_path: str, page: int) -> PageTarget:
    """資料フォルダ `world` の公開中の一覧から、`page` の選ばれた入力を返す（`page_target_in` と同じ）。"""
    from . import derived_generation
    from .. import worlds

    return page_target_in(derived_generation.active_ir_dir(worlds.derived_dir(world)), source_rel_path, page)
