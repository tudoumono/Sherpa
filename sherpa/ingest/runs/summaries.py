"""取り込みの回の記録（`extraction_snapshot`）に残す要約と、失敗した回のログ。"""
from __future__ import annotations

import logging

# MD 変換（取り込み進行ログ）は専用ログ（sherpa.ingest.convert）へまとめる（`sherpa/log_setup.py`・`derived/base.py` と同じ系統）
_log = logging.getLogger("sherpa.ingest.convert")


def _target_of(url: str) -> str:
    """URL/URI から「ホスト:ポート」だけを取り出す（失敗理由の表示用・userinfo/パスは落とす）。取り出せなければ "?"。例外は投げない。"""
    from urllib.parse import urlsplit
    try:
        u = urlsplit(url or "")
        host = u.hostname or ""
        if not host:
            return "?"
        return f"{host}:{u.port}" if u.port else host
    except (TypeError, ValueError):
        return "?"


# 「抽出不完全の疑い」一覧（失敗とは別枠・`failure_reasons.PARTIAL_EXTRACTION_ADVICE`）の上限
_PARTIAL_EXTRACTION_LIMIT = 200


def _office_md_stage_summary(drep: dict) -> dict:
    """`derived.publish.build_derived()` の要約3値（`_record` と PG replace 失敗パスの共通片）。"""
    return {"converted": drep.get("converted", 0), "failed": drep.get("failed", 0),
            "unsupported": drep.get("unsupported", 0)}


def _counts_summary(drep: dict | None, es_summary: dict | None, manifest: dict | None,
                    rows: list | None, scan_rep: dict | None = None, *,
                    scan_passes: int | None = None, graph_nodes: int | None = None,
                    graph_edges: int | None = None) -> dict:
    """`extraction_snapshot["counts"]`（走査/対象/変換/索引/埋め込みの件数・時間）を作る。

    取れない項目はキー自体を付けない（0 と欠落を区別する）。`_record` と PG replace 失敗パスの両方から呼ぶ。
    `legacy_converted`／`legacy_failed` はこの run で実際に前段変換した件数（変換キャッシュから復元した分は含まない）。
    `scan_rep`（`corpus_docs.scan_report()` の戻り値）があれば、本文が読めず対象外にした件数・拡張子別内訳・秘匿除外件数を合流する。
    """
    c: dict = {}
    if manifest is not None:
        c["scanned"] = len(manifest)              # 走査で見つけたファイル数
    if scan_passes is not None:
        c["scan_passes"] = scan_passes
    if rows is not None:                           # 台帳確定前に終わった失敗 run は欄ごと省略
        c["targeted"] = len(rows)                  # 取り込み対象＝台帳に載せた数
    if drep is not None:
        c["converted"] = drep.get("converted", 0)
        c["failed"] = drep.get("failed", 0)
        c["unsupported"] = drep.get("unsupported", 0)
        c["legacy_converted"] = drep.get("legacy_converted", 0)
        c["legacy_failed"] = len(drep.get("legacy_conversion_failures") or [])
        conversion = drep.get("conversion_metrics")
        if isinstance(conversion, dict):
            c["conversion"] = conversion
    if es_summary is not None:
        if es_summary.get("indexed") is not None:
            c["es_indexed"] = es_summary["indexed"]
        if es_summary.get("embedded") is not None:
            c["embedded_chunks"] = es_summary["embedded"]
        if es_summary.get("reused") is not None:
            c["reused_chunks"] = es_summary["reused"]
        if es_summary.get("embed_elapsed_ms") is not None:
            c["embed_elapsed_ms"] = es_summary["embed_elapsed_ms"]
        if isinstance(es_summary.get("embed_metrics"), dict):
            c["embedding"] = es_summary["embed_metrics"]
    if scan_rep is not None:
        c["unreachable_as_text"] = scan_rep.get("unreachable_as_text", 0)
        c["sensitive_excluded"] = scan_rep.get("sensitive_excluded", 0)
        by_ext = scan_rep.get("unreachable_as_text_by_ext")
        if by_ext:
            c["unreachable_as_text_by_ext"] = by_ext
        # 理由別内訳（判別不能／バイナリ）と、対象外にしない「一部が化けている」件数
        by_reason = scan_rep.get("unreachable_by_reason")
        if by_reason:
            c["unreachable_by_reason"] = by_reason
        encoding_partial = scan_rep.get("encoding_partial_count", 0)
        if encoding_partial:
            c["encoding_partial_count"] = encoding_partial
    scale: dict = {}
    if drep is not None:
        scale["formats"] = dict(drep.get("by_ext") or {})
    if graph_nodes is not None and graph_edges is not None:
        scale["graph"] = {"nodes": graph_nodes, "edges": graph_edges}
    embedding = c.get("embedding")
    if isinstance(embedding, dict):
        scale["embedding"] = {"bundles": embedding.get("bundle_count"),
                              "distinct_inputs": embedding.get("distinct_inputs")}
    if scale:
        c["scale"] = scale
    return c


def _partial_extraction_summary(drep: dict) -> dict:
    """`derived.publish.build_derived()` の `partial_extraction_suspected`（失敗ではない「要確認」一覧）を整形する。`_failed_files_summary` と同じ打ち切り契約。"""
    items = [e for e in (drep.get("partial_extraction_suspected") or []) if isinstance(e.get("doc"), str)]
    return {"items": items[:_PARTIAL_EXTRACTION_LIMIT], "total": len(items),
            "truncated": len(items) > _PARTIAL_EXTRACTION_LIMIT}


def _log_run_failure(world: str, run_id, flags) -> None:
    """失敗した run の理由（blocked と、資料単位でない warn の理由）を ERROR 1 行で残す。DB の記録を見なくても run ログで原因が分かる。"""
    reasons = [(f"{f['doc']}: " if f.get("doc") else "") + str(f.get("reason"))
               for f in flags if f.get("action") == "blocked" or (f.get("action") == "warn" and not f.get("doc"))]
    shown = "・".join(reasons[:3]) + (f"（ほか {len(reasons) - 3} 件）" if len(reasons) > 3 else "")
    _log.error("取り込みが失敗しました: world=%s run_id=%s 理由=%s", world, run_id, shown or "記録なし")
