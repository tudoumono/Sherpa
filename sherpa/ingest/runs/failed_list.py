"""失敗した資料の一覧（回の記録に残す分と、表 `world_failed_docs` に入れる分）。"""
from __future__ import annotations

import logging
import psycopg

from ... import store, worlds; from ...es import base, indices, freshness
from .. import failure_reasons; from ..derived import sigs, human_refresh
from ..failed_docs_derive import FAILURE_LIST_KEYS as _FAILURE_LIST_KEYS, failed_docs_from_derived as _failed_docs_from_derived, is_noise_rel as _is_noise_rel

# MD 変換（取り込み進行ログ）は専用ログ（sherpa.ingest.convert）へまとめる（`sherpa/log_setup.py`・`derived/base.py` と同じ系統）
_log = logging.getLogger("sherpa.ingest.convert")


# `derived.publish.build_derived()` の per-file 失敗リスト（`[{"doc": rel, "reason": str}]`）のキー。末尾の `_failures` を落とした残りを stage 名にする

_FAILED_FILES_LIMIT = 200   # `ingest_runs.extraction_snapshot` へ保存する件数の上限（超過分は total/truncated で示す）


def _failed_files_summary(drep: dict, manifest: dict | None = None) -> dict:
    """`derived.publish.build_derived()` の各段 `*_failures` を1つの一覧（rel＋stage＋理由コード）にまとめる。

    `reason` は `failure_reasons.classify()` の語彙（`detail` は分類前の生文字列）。`by_reason` は打ち切り前の全件の理由コード別件数。
    `items` は `_FAILED_FILES_LIMIT` 件で打ち切り、`total`・`truncated` を併記する。
    """
    items = []
    by_reason: dict[str, int] = {}
    for key in _FAILURE_LIST_KEYS:
        stage = key[: -len("_failures")]
        for entry in drep.get(key) or []:
            doc, raw_reason = entry.get("doc"), entry.get("reason")
            if not (isinstance(doc, str) and isinstance(raw_reason, str)) or _is_noise_rel(doc):
                continue
            desc = failure_reasons.describe(raw_reason)
            by_reason[desc["code"]] = by_reason.get(desc["code"], 0) + 1
            item = {"doc": doc, "stage": stage, "reason": desc["code"], "detail": desc["detail"]}
            stamp = (manifest or {}).get(doc)
            if isinstance(stamp, (list, tuple)) and len(stamp) == 3:
                item["size_bytes"] = stamp[2]
            if isinstance(entry.get("pdf_pages"), dict):
                item["pdf_pages"] = entry["pdf_pages"]       # 画像で読んだ PDF の読めなかったページ数
            items.append(item)
    return {"items": items[:_FAILED_FILES_LIMIT], "total": len(items),
            "truncated": len(items) > _FAILED_FILES_LIMIT, "by_reason": by_reason}


_FAILED_DOCS_SEEDED_MARKER = ".failed_docs_seeded"   # 派生領域ルート直下。失敗の一覧を一度でも記録した印（導入前の派生から集める初回の取り込みを一度で止める）


def _write_failed_docs_marker(world: str) -> None:
    try:
        (worlds.derived_dir(world) / _FAILED_DOCS_SEEDED_MARKER).write_text("1", encoding="utf-8")
    except OSError:
        _log.warning("失敗の一覧の記録済みの印を書けませんでした: world=%s", world, exc_info=True)


def _seed_failed_docs_locked(world: str) -> bool:
    """失敗の一覧が未記録の資料フォルダへ、公開中の派生から集めた失敗を一度だけ入れる（`store.world_lock` 保持中に呼ぶ）。

    表に行があるとき・印があるときは何もしない。入れたら（0 件でも）印を書き、二度目は走らない。
    """
    if not worlds.derived_dir(world).is_dir() or (worlds.derived_dir(world) / _FAILED_DOCS_SEEDED_MARKER).exists():
        return False
    if not store.list_failed_docs(world):
        found = _failed_docs_from_derived(world)
        if found:
            store.replace_failed_docs(world, found)
    _write_failed_docs_marker(world)
    return True


def _settle_notice_markers(world: str, sig: str | None) -> None:
    """失敗の知らせの文書が版の判定に入っていた旧い派生（`.document_ir_sig`・`.human_md_es_sig` が無いまま残ったもの）の印を確定する。

    ① 知らせ以外の IR が揃っていれば `.document_ir_sig` を確定する。② 失敗の一覧に文書があり、ES の索引が最後まで書き終えた状態
    （`content_sig`・`doc_count` が揃い `human_md_sig` だけ未確定）なら `.human_md_es_sig` と ES の meta を確定する。
    どちらも派生・ES を読む・印を書くだけで、変換・索引・グラフの作り直しは起こさない（`store.world_lock` 保持中に呼ぶ）。
    """
    wd, dmd = worlds.world_dir(world), worlds.derived_md_dir(world)
    if not wd or not dmd.exists():
        return
    sigs.settle_document_ir_sig_for_notices(wd, dmd, world=world)
    if (sig and not (dmd / sigs._HUMAN_MD_ES_SIG_MARKER).exists() and store.list_failed_docs(world)
            and base.available() and not human_refresh.human_md_sig_drift(wd, dmd, world=world)):
        meta = indices._index_meta(world) or {}
        n = indices.count(world)
        if (n and meta.get("content_sig") == sig and meta.get("doc_count") == n
                and meta.get("human_md_sig") is None
                and sigs.confirm_human_md_es_sig(wd, dmd, world=world)):
            freshness.confirm_human_md_meta(world)


def seed_failed_docs_once(world: str) -> bool:
    """`_seed_failed_docs_locked` を、取り込みが走っていないときだけ（ロックを待たずに）行う。画面の読み出しから呼ぶ。"""
    if not worlds.derived_dir(world).is_dir() or (worlds.derived_dir(world) / _FAILED_DOCS_SEEDED_MARKER).exists():
        return False
    try:
        with store.world_lock(world, timeout_ms=200):
            return _seed_failed_docs_locked(world)
    except psycopg.errors.LockNotAvailable:
        return False
    except Exception:
        _log.warning("失敗の一覧の初回の記録に失敗しました（次回に再試行）: world=%s", world, exc_info=True)
        return False


def failed_files_from_table(world: str, snapshot_failed_files: dict | None = None) -> dict | None:
    """失敗の一覧（`world_failed_docs`）を `extraction_snapshot.failed_files` と同じ形で返す。行が無ければ None。

    表が持たない PDF のページ内訳（`pdf_pages`）は、最新 run の `snapshot_failed_files` に同じ文書があれば引き継ぐ。
    """
    summ = store.summarize_failed_docs(world, _FAILED_FILES_LIMIT)
    if not summ["total"]:
        return None
    details = {(it.get("doc"), it.get("detail")): it for it in ((snapshot_failed_files or {}).get("items") or [])
               if isinstance(it, dict) and isinstance(it.get("detail"), str)}
    pages = {it["doc"]: it["pdf_pages"] for it in ((snapshot_failed_files or {}).get("items") or [])
             if isinstance(it, dict) and isinstance(it.get("pdf_pages"), dict)}
    items = []
    for r in summ["head"]:
        desc = failure_reasons.describe(r["reason"])
        item = {"doc": r["rel"], "stage": "failed", "reason": desc["code"], "detail": desc["detail"]}
        detail = details.get((r["rel"], desc["detail"]))
        if detail:
            item["stage"] = detail.get("stage") or "failed"
            if "size_bytes" in detail:
                item["size_bytes"] = detail["size_bytes"]
        if r["rel"] in pages:
            item["pdf_pages"] = pages[r["rel"]]
        items.append(item)
    by_reason: dict[str, int] = {}
    for raw, n in summ["by_raw_reason"].items():
        code = failure_reasons.describe(raw)["code"]
        by_reason[code] = by_reason.get(code, 0) + n
    return {"items": items, "total": summ["total"],
            "truncated": summ["total"] > _FAILED_FILES_LIMIT, "by_reason": by_reason}
