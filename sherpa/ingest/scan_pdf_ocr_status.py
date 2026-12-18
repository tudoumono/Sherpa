"""文字の層が無いスキャン PDF（来歴 method=`pdf_scan_ocr`）の OCR の状態を、失敗の一覧へ反映する。

取り込みの回の失敗の一覧の置き換えの後（全件 run の後・unchanged の分岐の後）に `settle` を呼ぶ。読み取りが動いていない・
終わったのに grep 用の平文が無い文書を `ocr_unavailable`／`ocr_failed` で載せ、平文がある文書は外す。best-effort で、取り込みの成否には影響しない。
設計: docs/design/rag.md「全体の流れ」
"""
from __future__ import annotations

import logging
from pathlib import Path

from .. import json_io, store, worlds
from . import ocr_text, ocr_text_sync; from .derived import ocr_routes

_log = logging.getLogger("sherpa.ingest.convert")

SCAN_OCR_METHOD = "pdf_scan_ocr"
REASON_UNAVAILABLE = "ocr_unavailable"
REASON_FAILED = "ocr_failed"
_OCR_REASONS = frozenset({REASON_UNAVAILABLE, REASON_FAILED})
_META_SUFFIX = ".md.meta.json"


def scan_ocr_rels(world: str) -> list[str]:
    """公開中の人向け MD の来歴（`*.md.meta.json`）から、method が `pdf_scan_ocr` の資料の rel を昇順で返す。meta.json だけを読む。"""
    dmd = worlds.derived_md_dir(world)
    if not dmd.is_dir():
        return []
    out = []
    for meta_path in sorted(dmd.rglob("*" + _META_SUFFIX)):
        try:
            if SCAN_OCR_METHOD not in meta_path.read_text(encoding="utf-8"):
                continue
        except OSError:
            continue
        meta = json_io.read_json(meta_path, default=None)
        if isinstance(meta, dict) and meta.get("method") == SCAN_OCR_METHOD:
            out.append(meta_path.relative_to(dmd).as_posix()[: -len(_META_SUFFIX)])
    return out


def has_ocr_text(tree: Path | None, rel: str, ir_path: Path) -> bool:
    """その文書の今の中身（公開中の Evidence）の grep 用の OCR の平文があるか（平文は検索できる文字があるときだけ置く）。"""
    if tree is None:
        return False
    header = ocr_text.read_header(ocr_text.document_path(tree, rel))
    return header is not None and header["content"] == ocr_text_sync.evidence_content_hash(ir_path)


def settle(world: str) -> None:
    """スキャン PDF ごとに OCR の状態を評価し、失敗の一覧を更新する（`store.world_lock` 保持中に呼ぶ）。

    ① grep 用の平文がある → ocr_* の記録を外す ② OCR を止めている・OCR worker が使えない → `ocr_unavailable`
    ③ その文書の仕事が全て終わり公開も済んでいるのに平文が無い → `ocr_failed` ④ 処理待ち・処理中・公開待ち → 何もしない。
    """
    try:
        _settle(world)
    except Exception:
        _log.warning("スキャン PDF の OCR の状態の評価に失敗しました（取り込み自体は継続）: world=%s", world, exc_info=True)


def _settle(world: str) -> None:
    rels = scan_ocr_rels(world)
    if not rels:
        return
    recorded = {r["rel"]: r["reason"] for r in store.list_failed_docs(world)}
    tree = worlds.observation_tree_dir(world)
    ir_dir = worlds.derived_ir_dir(world)
    pending = []
    for rel in rels:
        if has_ocr_text(tree, rel, Path(str(ir_dir.joinpath(*rel.split("/"))) + ".evidence.json")):
            if recorded.get(rel) in _OCR_REASONS:
                store.remove_failed_doc(world, rel)
        else:
            pending.append(rel)
    if not pending:
        return

    from ..store import ocr_documents, ocr_jobs
    from . import ocr_engine

    if not ocr_routes.ocr_enabled() or not ocr_jobs.worker_availability_summary(ocr_engine.profile_hash())["available"]:
        reason = REASON_UNAVAILABLE
    else:
        settled = ocr_documents.settled_documents(world, pending, engine_profile_hash=ocr_engine.profile_hash())
        pending = [rel for rel in pending if rel in settled]     # 処理待ち・処理中・公開待ちの文書は外す
        reason = REASON_FAILED
    for rel in pending:
        if recorded.get(rel) != reason:
            store.record_failed_doc(world, rel, reason)
