"""Elasticsearch への反映の要約と、ベクトルの無いチャンクの足し直し。"""
from __future__ import annotations

import logging

from ... import store; from ...es import doc_replace, missing_vectors, indices
from .. import background
from ..es_reflect import index_world_with_human_md_holdback  # noqa: F401

# MD 変換（取り込み進行ログ）は専用ログ（sherpa.ingest.convert）へまとめる（`sherpa/log_setup.py`・`derived/base.py` と同じ系統）
_log = logging.getLogger("sherpa.ingest.convert")


def _es_summary(esr) -> dict:
    """`es.build.index_world()` の結果から `extraction_snapshot.es` に残す要約を作る（counts の元データ＋取り込みの状態へ出す落とし・粗くした記録）。
    `rag_degraded`（粗い区切りへ退避・本文の読み取り失敗・空文書の件数）と `rag_degraded_by_reason`（理由別）、`embed_degraded`（ベクトルを持つチャンクが 1 件も無い）、`shortfall_bytes`（作り直しの空き不足で足りなかった量）、`vectors_missing`（ベクトルの無いチャンクの数）、`vectors_filled`（後から足した数）、`update`（ES の部分更新か全体の作り直しか・全体へ戻した理由・`es.partial.update_world`）は、あるときだけ載せる。
    """
    r = esr if isinstance(esr, dict) else {}
    out = {"available": r.get("available") if r else None, "error": r.get("error") if r else None,
           "chunks": r.get("chunks") if r else None, "indexed": r.get("indexed") if r else None,
           "embedded": r.get("embedded") if r else None, "reused": r.get("reused") if r else None,
           "embed_elapsed_ms": r.get("embed_elapsed_ms") if r else None}
    if isinstance(r.get("embed_metrics"), dict):
        out["embed_metrics"] = r["embed_metrics"]
    for key in ("rag_degraded", "rag_degraded_by_reason", "embed_degraded", "shortfall_bytes",
                "vectors_missing", "vectors_filled", "update"):
        if r.get(key):
            out[key] = r[key]
    return out


def _fill_missing_vectors_step(world: str, ingest_no: int) -> dict | None:
    """ベクトルの無いチャンクを足し直す（取り込みの最後・best-effort）。失敗は取り込みの成否に影響させない。停止要求（`StopRequested`）だけは呼び出し元へ通す。"""
    try:
        return missing_vectors.fill_missing_vectors(world, ingest_no=ingest_no)
    except background.StopRequested:
        raise
    except Exception:
        _log.warning("ベクトルの足し直しで例外が発生しました（次回 sync で再試行）: world=%s", world, exc_info=True)
        return None


def _previous_es_summary(world: str) -> dict | None:
    """ES へ触れた直近の成功の要約（足し直しだけの更新が、前の要約の注意（粗い区切りなど）を引き継ぐため）。間の失敗・不達の記録の件数によらない。"""
    try:
        return store.get_latest_es_success(world)
    except Exception:
        _log.debug("直近の ES の要約の取得に失敗しました（best-effort）", exc_info=True)
    return None


def _with_fill(es_summary: dict | None, fill: dict | None, world: str) -> dict | None:
    """足し直しの結果（残り `vectors_missing`・足した `vectors_filled`）を ES の要約へ重ねる。足すものも残りも無ければそのまま。
    ES を張り直していない run（要約なし）では、前回の要約を引き継いで重ねる（通知が「今の ES の状態」を表すよう、足し直しだけの更新も完全な要約を残す）。"""
    if not fill or not (fill.get("filled") or fill.get("missing")):
        return es_summary
    base = es_summary if es_summary is not None else (_previous_es_summary(world) or _es_summary(
        {"available": True, "error": None, "chunks": indices.count(world)}))
    out = dict(base)
    if fill.get("filled"):
        out.pop("embed_degraded", None)     # ベクトルが 1 件も無い、は足せた時点で成り立たない
    out.pop("vectors_missing", None)
    out.pop("vectors_filled", None)
    if fill.get("missing"):
        out["vectors_missing"] = fill["missing"]
    if fill.get("filled"):
        out["vectors_filled"] = fill["filled"]
    return out


def _merge_es_runs(prev_summary, prev_timing, new_summary, new_timing):
    """同一 run で ES 再索引が 2 回走ったときの統計を合成する。`prev_*` が None なら `new_*` をそのまま返す。

    所要時間と埋め込み（`embedded`・`reused`・`embed_elapsed_ms`）は累積、`started_at` は初回、`finished_at` は最終、
    索引件数（`indexed`・`chunks`）・状態（`available`・`error`）・規模（`embed_metrics` の `bundle_count`・`distinct_inputs`）は最終回の値。"""
    if prev_summary is None and prev_timing is None:
        return new_summary, new_timing
    def _add(a, b):
        if a is None and b is None:
            return None
        return (a or 0) + (b or 0)
    summary = dict(new_summary)
    if prev_summary:
        summary["embedded"] = _add(prev_summary.get("embedded"), new_summary.get("embedded"))
        summary["reused"] = _add(prev_summary.get("reused"), new_summary.get("reused"))
        summary["embed_elapsed_ms"] = _add(prev_summary.get("embed_elapsed_ms"), new_summary.get("embed_elapsed_ms"))
        previous_metrics = prev_summary.get("embed_metrics")
        current_metrics = new_summary.get("embed_metrics")
        if isinstance(previous_metrics, dict) and isinstance(current_metrics, dict):
            merged_metrics = dict(current_metrics)
            for key in ("new", "api_calls", "api_cumulative_ms"):
                merged_metrics[key] = _add(previous_metrics.get(key), current_metrics.get(key))
            for key in ("bundle_count", "distinct_inputs"):
                if current_metrics.get(key) is None and previous_metrics.get(key) is not None:
                    merged_metrics[key] = previous_metrics[key]
            old_tokens, new_tokens = previous_metrics.get("new_input_tokens"), current_metrics.get("new_input_tokens")
            merged_metrics["new_input_tokens"] = (_add(old_tokens, new_tokens)
                                                   if old_tokens is not None and new_tokens is not None else None)
            old_wall, new_wall = previous_metrics.get("wall_ms"), current_metrics.get("wall_ms")
            if isinstance(old_wall, dict) and isinstance(new_wall, dict):
                merged_metrics["wall_ms"] = {key: _add(old_wall.get(key), new_wall.get(key))
                                             for key in ("api_wait", "cache_lookup", "other", "total")}
            old_reused, new_reused = previous_metrics.get("reused"), current_metrics.get("reused")
            if isinstance(old_reused, dict) and isinstance(new_reused, dict):
                merged_metrics["reused"] = {**new_reused,
                                            "total": _add(old_reused.get("total"), new_reused.get("total"))}
            summary["embed_metrics"] = merged_metrics
    timing = dict(new_timing)
    if prev_timing:
        timing["started_at"] = prev_timing.get("started_at") or new_timing.get("started_at")
        timing["elapsed_ms"] = _add(prev_timing.get("elapsed_ms"), new_timing.get("elapsed_ms"))
    return summary, timing


def replace_docs(world: str, docs: list, *, row, content_sig: str, what: str, res_map: dict | None = None) -> tuple[dict, str | None]:
    """渡した文書（`(rel, 原本の Path)` の並び）の ES の切れ端を入れ替え、回の記録に残す `es` と、失敗の理由（入れ替えられたら None）を返す。
    空きの不足（`background.LowDiskStop`）は失敗にせず呼び出し元へ通す。`res_map`（重要度の解決結果）は `doc_replace.replace_documents` へ渡す。
    """
    try:
        esr = doc_replace.replace_documents(world, docs, row=row, content_sig=content_sig,
                                            **({"res_map": res_map} if res_map is not None else {}))
    except background.LowDiskStop:
        raise
    except Exception as e:
        _log.warning("%sの ES の入れ替えに失敗しました: world=%s", what, world, exc_info=True)
        esr = {"available": None, "error": e.__class__.__name__}
    es = {"available": esr.get("available"), "error": esr.get("error"), "chunks": esr.get("chunks"),
          "index_chunks": esr.get("doc_count"), "indexed": None, "embedded": esr.get("embedded"),
          "reused": esr.get("reused"), "embed_elapsed_ms": None}
    if esr.get("available") is not True or esr.get("error"):
        return es, esr.get("error") or "unavailable"
    return es, None
