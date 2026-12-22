"""grep が歩く OCR の平文の木（`{observation_dir}/ocr-text/{rel}.ocr.md`）の扱い: 根・名前の解決・当たりの印・枠・未処理の数。
範囲・秘匿・管理者の除外・層は原本の名前で、派生 MD と同じ所（`grep_tool._resolve_entry`）で効かせる。
設計: docs/design/rag.md「読み取り部品の道具」
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from .ingest import ocr_text

_log = logging.getLogger("sherpa")

OCR_ROOT = "ocr"            # grep の根の印（`roots_spec` の 2 つ目）。派生 MD と同じく真として扱われる
OCR_SHARE = 3               # 1 回の検索の OCR の当たりの枠＝件数の上限の 1/OCR_SHARE（本文の枠とは別）
OCR_MORE_COUNT_MAX = 500    # 枠を超えた OCR の当たりを数える上限
_PENDING_TTL_SEC = 60.0
_PENDING_CONNECT_SEC = 2.0
_PENDING_STATEMENT_MS = 2000
_pending_cache: dict[tuple[str, str | None], tuple[float, list[str] | None]] = {}
_pending_lock = threading.Lock()


def text_root(world: str) -> Path | None:
    """資料フォルダの OCR の平文の木。置き場が無い・リンク・設定の不備は None。"""
    from . import worlds
    return worlds.observation_tree_dir(world)


def quota(max_hits: int) -> int:
    """1 回の検索で OCR の当たりに使える件数。"""
    return max(1, max_hits // OCR_SHARE) if max_hits > 0 else 0


def origin_of(name: str) -> str | None:
    """平文の物理名（木の中の相対）→ 原本の相対パス。平文の名前でなければ None。"""
    return name[: -len(ocr_text.SUFFIX)] if name.endswith(ocr_text.SUFFIX) and len(name) > len(ocr_text.SUFFIX) else None


def read_doc_id(rel: str) -> str:
    """前後を読む道具（read_around・read_doc）に渡すと平文を開く doc_id。"""
    return rel + ocr_text.SUFFIX


def _open_hint(world: str, rel: str, section: dict, deadline: float | None, digests: dict) -> dict | None:
    """図の配置は原本で確かめる。Office の位置は ocr_text.place_label の表記が一意なときだけ使う。"""
    from . import image_input
    ext = Path(rel).suffix.lower()
    if ext == ".pdf":
        pages = section.get("pages") or []
        if len(pages) == len(section.get("places") or []) == 1 and pages[0] > 0:
            return {"tool": "pdf_page_image", "doc_id": rel, "page": pages[0]}
        return None
    places = section.get("places") or []
    place = places[0] if len(places) == 1 else ""
    if ext == ".pptx":
        slide = re.fullmatch(r"スライド ([1-9][0-9]*)", place)
        if slide:
            return {"tool": "pptx_slides", "doc_id": rel, "pages": slide[1], "diagram": True}
    elif ext == ".xlsx":
        cells = re.fullmatch(r"シート「(.+)」 ([A-Z]{1,3}[1-9][0-9]{0,6}(?::[A-Z]{1,3}[1-9][0-9]{0,6})?)", place)
        if cells:
            return {"tool": "xlsx_range", "doc_id": rel, "sheet": cells[1], "range": cells[2], "diagram": True}
    elif section.get("image_id"):
        return image_input.asset_hint(world, rel, section["image_id"], section["image_sha256"],
                                      deadline=deadline, digests=digests)
    return None


def annotate(hits: Iterable[dict], world: str, *, deadline: float | None = None, stats: dict | None = None) -> None:
    """OCR の当たりに、画像 ID・画像のハッシュ・場所・スキャン PDF か・原画像の開き方を付ける。"""
    from . import image_input
    digests: dict = {}

    def expired() -> bool:
        if deadline is None or time.monotonic() < deadline:
            return False
        if stats is not None:
            stats["ocr_partial"] = True
        return True

    for hit in hits:
        if hit.get("source") != "ocr":
            continue
        section, header = {}, {}
        if not expired():
            section = ocr_text.section_at(hit["path"], (hit.get("span") or [0])[0]) or {}
            if not expired():
                header = ocr_text.read_header(hit["path"]) or {}
        rel = hit["doc_id"]
        info = {"image_id": section.get("image_id"), "image_sha256": section.get("image_sha256"),
                "places": section.get("places", []), "read_doc_id": read_doc_id(rel),
                "notice": "OCR は文字の手掛かり。現行原本との一致、矢印の向き・接続・分岐は未確認。"}
        if header.get("kind") in ("スキャン PDF", "単体の画像"):
            info["document_kind"] = header["kind"]
        hit["ocr"] = info
        if expired() or header.get("source") != rel or not image_input.mcp_image_input():
            continue
        hint = _open_hint(world, rel, section, deadline, digests)
        if not expired() and hint:
            info["open"] = hint


def _pending_rels(world: str) -> list[str] | None:
    """OCR が済んでいない画像を持つ文書の一覧（資料フォルダの世代ごとに一定の時間だけ覚える）。読めなければ None。"""
    from . import worlds
    from .ingest import derived_generation
    from .store import ocr_documents
    try:
        generation = derived_generation.active_generation_id(worlds.derived_dir(world))
    except (OSError, ValueError):
        generation = None
    key = (world, generation)
    now = time.monotonic()
    with _pending_lock:
        got = _pending_cache.get(key)
        if got is not None and now - got[0] < _PENDING_TTL_SEC:
            return got[1]
    try:
        rels: list[str] | None = ocr_documents.pending_documents(
            world, connect_timeout=_PENDING_CONNECT_SEC, statement_timeout_ms=_PENDING_STATEMENT_MS)
    except Exception:
        _log.info("grep_search: OCR が済んでいない文書の数を読めませんでした", exc_info=True)
        rels = None
    with _pending_lock:
        _pending_cache[key] = (now, rels)
    return rels


def pending_budget() -> float:
    return _PENDING_CONNECT_SEC + _PENDING_STATEMENT_MS / 1000


def pending_count(world: str, scope_paths, rules) -> int | None:
    """検索した範囲で、OCR が済んでいない画像を持つ文書の数（秘匿名・管理者の除外は数えない）。読めなければ None。"""
    from . import scope
    from .ingest import text_kind
    rels = _pending_rels(world)
    if rels is None:
        return None
    return sum(1 for rel in rels if scope.in_scope(rel, scope_paths) and not rules.excluded(rel)
               and not text_kind.is_sensitive_doc_id(rel))
