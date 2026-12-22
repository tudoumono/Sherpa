"""取り込み状況の要約（取り込みの記録の読み出し・作り置き・ES の状態・通知）。ルートは持たない。"""
from __future__ import annotations

import threading
import time

from fastapi import HTTPException

from sherpa import corpus_docs, store
from sherpa.ingest import failure_reasons
from sherpa.ingest.runs import failed_list
from sherpa.routers.ingest_messages import (
    action_availability as _action_availability,
    last_failure_message as _last_failure_message,
    with_unfinished,
)
from sherpa.routers.es_failure import ES_ERRORS_OLD_INDEX_KEPT, es_error_text, es_index_chunks, old_index_kept

from . import base


# `rag_degraded_by_reason` のうち「粗い区切りで索引した」ではなく別の通知になる理由。
_ES_NOT_COARSE_REASONS = ("empty_text", "text_read_failed")


def _ingest_notices(rep: dict, flag_counts: dict, es_stage) -> list[dict]:
    """取り込みで黙って落とした・粗くしたものを `[{code, count}]` にまとめる（件数のみ・名前は出さない）。
    走査（`rep["walk_skipped"]`）・関係グラフ（action の無い `dropped_syntax`/`unreadable_mention_doc` flag を打切り前の全件から数えた `flag_counts`）・全文索引（`es_stage`）の順。
    """
    out: list[dict] = []

    def _add(code: str, count) -> None:
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            out.append({"code": code, "count": count})

    walk = rep.get("walk_skipped")
    for key in ("symlink", "unreadable_dir", "unreadable_file", "outside_root"):
        _add("walk_" + key, walk.get(key) if isinstance(walk, dict) else None)
    _add("graph_source_unparsed", flag_counts["unparsed_syntax"])
    _add("graph_source_oversize", flag_counts["unparsed_oversize"])
    _add("graph_mention_doc_unreadable", flag_counts["mention_unreadable"])
    # MD 化で作れなかった文書が候補の一定割合を超えた（公開と全文検索・埋め込みは進めている。各文書は失敗の一覧に載る）
    _add("md_docs_failed_many", flag_counts["md_failed_many"])
    if isinstance(es_stage, dict):
        by_reason = es_stage.get("rag_degraded_by_reason")
        by_reason = by_reason if isinstance(by_reason, dict) else {}
        _add("es_rag_degraded", sum(v for k, v in by_reason.items()
                                   if k not in _ES_NOT_COARSE_REASONS and isinstance(v, int)))
        _add("es_text_read_failed", by_reason.get("text_read_failed"))
        _add("es_empty_text", by_reason.get("empty_text"))
        _add("es_embed_failed_bm25_only", 1 if es_stage.get("embed_degraded") is True else 0)
        if es_stage.get("embed_degraded") is not True:   # 全部が未変換なら上の通知で足りる
            _add("es_vectors_missing", es_stage.get("vectors_missing"))
    return out


def _ingest_summary(wid: str, row: dict, state: dict | None = None) -> dict:
    """取り込み状況の要約: インデックス件数・未対応(Office/PDF)件数・関係グラフ・ES 全文索引のチャンク数。
    `row`＝呼び出し元が取得済みの world 登録行（`store.get_world(wid)`・ここでは読み直さない）。
    最終 ingest run の status と warn/blocked 理由も含める。`last_run_warnings` は reason 文字列のみの一覧で、対象ファイルが特定できる blocked flag は `last_run_blocked`（`doc`/`reason`）で別途通す。どちらも `extraction_snapshot.flags` の先頭 `_STATUS_FLAGS_LIMIT` 件から導出し、`last_run_flags_total`/`last_run_flags_truncated` で打切りの有無を示す。
    `scanned`〜`unreadable` は `row["last_scan_report"]` を読むだけでフォルダを歩かない。graph/ES 件数も `graph_view()` や ES live `_count` は呼ばず、graph は最新の反映済み run（`store.get_latest_published_run_summary`）の `published_snapshot`、ES は別クエリ（`store.get_latest_es_run_summary`）の `extraction_snapshot.es` から読む（完了境界が異なり別々の run を指しうる）。run の記録は `_run_state` が必要な値だけを DB 側で取り出す（`flags` 全件・`published_snapshot` を丸ごと読まない）。DB 例外は捕捉せず呼び出し元へ伝播させる（全ゼロへ縮退しない）。キャッシュが無い world は全ゼロ＋`counts_as_of=None`（件数未確認・利用者が「件数を数え直す」を押すまで待つ）。
    `failed_files` は失敗の一覧（`world_failed_docs`）由来、`partial_extraction_suspected`/`stage_summary`（`stage_timings`/`counts` を含む）は最新 run の `extraction_snapshot` 由来（無ければ None）。`failure_reason_catalog`/`partial_extraction_advice` は静的な辞書（`sherpa.ingest.failure_reasons` が真実源）。
    `last_run_id` は背景実行の受付応答の `run_id` と対応付ける。`running_progress` は実行中（`status` が `queued`／`extracting` かつ `progress` がある）時だけ `{stage, stage_label, done, total, updated_at}`（資料画面はこの間だけ数秒間隔でポーリングする）。段の中の小さな段が動いている間は `step`・`step_label`・`step_done`・`step_total`・`step_started_at` も付く。
    `state`＝`_run_state_cached(wid)` の結果（省略時は毎回 `_run_state(wid)` を引く）。
    """
    rep = row.get("last_scan_report")
    counts_as_of = row.get("last_scan_report_at")
    if not isinstance(rep, dict):
        rep = corpus_docs.empty_scan_report()
        counts_as_of = None
    elif corpus_docs.scan_report_missing_fields(rep):
        # `scan_report()` に項目が追加される前に保存された旧形式の集計は新しいキーを持たず、response_model の必須項目が欠けると 500 になる。欠けたキーだけ `empty_scan_report()` の既定値（0/空）で補い、`counts_as_of` は `None`（件数未確認）にする（補った 0 を古い時刻と一緒に返して実測 0 件に見せない）。
        rep = {**corpus_docs.empty_scan_report(), **rep}
        counts_as_of = None
    st = state if state is not None else _run_state(wid)
    last_status = st["last_run_status"]
    ingest_active, actions = _action_availability(last_status, st.get("unfinished"))
    completed_at = st.get("last_completed_at")
    last_completed_at = str(completed_at) if completed_at else None
    prior_failure = st.get("prior_failure") if ingest_active else None
    if prior_failure:
        failure_message = _last_failure_message("failed", prior_failure["warnings"], prior_failure["blocked"])
    else:
        failure_message = _last_failure_message(last_status, st["last_run_warnings"], st["last_run_blocked"])
    if not ingest_active:
        failure_message = with_unfinished(failure_message, st.get("unfinished"))
    completed_counts = None
    if last_completed_at and counts_as_of:
        completed_counts = {
            "as_of": str(counts_as_of),
            "scanned": rep["scanned"],
            "indexed": rep["indexed"],
            "office_failed": rep["office_failed"],
        }
    return {**rep, "counts_as_of": str(counts_as_of) if counts_as_of else None,
            "graph_nodes": st["graph_nodes"], "graph_edges": st["graph_edges"], "es_chunks": st["es_chunks"],
            "es_state": st["es_state"], "es_error": st["es_error"], "es_index_kept": st["es_index_kept"],
            "ingest_notices": _ingest_notices(rep, st["flag_counts"], st["es_notice_stage"]),
            "last_run_id": st["last_run_id"],
            "last_run_status": last_status, "last_run_warnings": st["last_run_warnings"],
            "last_run_interrupted": st["last_run_interrupted"],
            "last_run_blocked": st["last_run_blocked"],
            "last_run_flags_total": st["last_run_flags_total"],
            "last_run_flags_truncated": st["last_run_flags_truncated"],
            "last_completed_at": last_completed_at,
            "last_completed_counts": completed_counts,
            "last_failure_message": failure_message,
            "last_failure_retrying": bool(prior_failure),
            "ingest_active": ingest_active,
            "actions": actions,
            "failed_files": st["failed_files"],
            "partial_extraction_suspected": st["partial_extraction_suspected"],
            "stage_summary": st["stage_summary"],
            "running_progress": base._plain_progress(st["running_progress"]),
            "failure_reason_catalog": failure_reasons.REASON_CATALOG,
            "partial_extraction_advice": failure_reasons.PARTIAL_EXTRACTION_ADVICE}


def _warns_and_blocked(flags: list) -> tuple[list[str], list[dict]]:
    warns = [f.get("reason") for f in flags
             if isinstance(f, dict) and f.get("action") in ("warn", "blocked") and f.get("reason")]
    blocked = [{"doc": f.get("doc"), "reason": f.get("reason")} for f in flags
               if isinstance(f, dict) and f.get("action") == "blocked"
               and isinstance(f.get("doc"), str) and f.get("reason")]
    return warns, blocked


def _run_state(wid: str) -> dict:
    """最新 run・反映済み run・ES の記録・失敗の一覧から、状態画面に要る値を取り出す（取り込みの記録だけに依存する部分）。
    `flags` は DB 側で数える・先頭だけ取る（`store.get_latest_run_status`）。`extraction_snapshot` を丸ごと読まない。
    """
    store.close_dead_extracting(wid)   # 持ち主の居ない「実行中」の回は、読む前に失敗で閉じる（動いている回は lock があるので閉じない）
    last = store.get_latest_run_status(wid, base._STATUS_FLAGS_LIMIT)
    snap = (last or {}).get("extraction_snapshot")
    snap = snap if isinstance(snap, dict) else {}  # JSONB は dict 以外もありうる（500 にしない）。
    flags_total = (last or {}).get("flags_total") or 0
    flags_truncated = flags_total > base._STATUS_FLAGS_LIMIT
    flags = (last or {}).get("flags_head") or []
    flag_counts = (last or {}).get("flag_counts") or {
        "always_shown": [], "unparsed_syntax": 0, "unparsed_oversize": 0, "mention_unreadable": 0, "md_failed_many": 0}
    warns, blocked = _warns_and_blocked(flags)
    for _r in ("plugin_failed", "rebind_failed_rolled_back", "rebind_rollback_failed"):
        if _r not in warns and _r in flag_counts["always_shown"]:
            warns.append(_r)   # 切り詰めの外にあっても取り込み画面の注意に必ず出す（参照先の変更の結果も同じ）
    failed_list.seed_failed_docs_once(wid)   # 失敗の一覧の導入前に取り込んだ資料フォルダは、初回だけ派生から集めて入れる
    failed_files = failed_list.failed_files_from_table(wid, snap.get("failed_files"))   # 失敗の一覧は表から読む（変化の無い更新で消えない）
    partial = snap.get("partial_extraction_suspected")
    office_md_stage, es_stage, neo4j_stage = snap.get("office_md"), snap.get("es"), snap.get("neo4j")
    # `stage_timings`（段ごとの開始・終了・所要 ms）と `counts` も最新 run の extraction_snapshot 由来（既存キーは不変・追加のみ）。
    stage_timings, counts = snap.get("stage_timings"), snap.get("counts")
    stage_summary = None
    if (isinstance(office_md_stage, dict) or isinstance(es_stage, dict) or isinstance(neo4j_stage, dict)
            or isinstance(stage_timings, dict) or isinstance(counts, dict)):
        stage_summary = {
            "office_md": office_md_stage if isinstance(office_md_stage, dict) else None,
            "es": es_stage if isinstance(es_stage, dict) else None,
            "neo4j": neo4j_stage if isinstance(neo4j_stage, dict) else None,
            "stage_timings": stage_timings if isinstance(stage_timings, dict) else None,
            "counts": counts if isinstance(counts, dict) else None,
        }
    published = store.get_latest_published_run_summary(wid)
    graph_nodes = graph_edges = 0
    if published:
        pub_snap = published.get("published_snapshot")
        pub_snap = pub_snap if isinstance(pub_snap, dict) else {}
        graph_nodes = pub_snap.get("nodes") or 0
        graph_edges = pub_snap.get("edges") or 0
    es_chunks = None
    # graph（Neo4j）と ES は反映の完了境界が異なる（台帳 replace 失敗の run は Neo4j へは反映済みでも ES へは未到達）。`get_latest_published_run_summary` を ES にも使うと、実際に ES へ触れた直近の run を隠すため、ES 専用の別クエリ（`extraction_snapshot ? 'es'` で絞り込み済み）を使う。
    es_run = store.get_latest_es_run_summary(wid)
    if es_run:
        es_ext = es_run.get("extraction_snapshot")
        es_ext = es_ext if isinstance(es_ext, dict) else {}
        pub_es = es_ext.get("es")
        # bulk 投入が実際に成功した（`available is True` かつ `error` 無し）ときだけ chunks を件数として見せる（不明なときは None＝UI「不明」表示）。
        if isinstance(pub_es, dict) and pub_es.get("available") is True and not pub_es.get("error"):
            es_chunks = es_index_chunks(pub_es)
    # 実行中（`status` が `queued`／`extracting`）の run だけ進捗を載せる。`extracting` は `reflect=False`（staging・テスト専用経路）の成功時終端状態でもあるため、`progress` 自体の有無で最終判定する。
    last_status = (last or {}).get("status")
    running_progress = (last or {}).get("progress") if last_status in ("queued", "extracting") else None
    running_progress = running_progress if isinstance(running_progress, dict) else None
    # 実行中・待機中の run は失敗の理由を持たない。直前の終端 run が失敗なら、今の run が正常に終わるまでその理由を出し続ける。
    prior_failure = None
    if last_status in ("queued", "extracting"):
        prev = store.get_latest_terminal_run_failure(wid, base._STATUS_FLAGS_LIMIT)
        if prev and prev.get("status") == "failed":
            prev_flags = prev.get("flags_head")
            prior_warns, prior_blocked = _warns_and_blocked(prev_flags if isinstance(prev_flags, list) else [])
            prior_failure = {"warnings": prior_warns, "blocked": prior_blocked}
    # 状態判定は「反映済みか」を問わない直近の ES 記録から（変更なしの再索引失敗も拾う）。
    es_attempts = store.get_recent_es_attempts(wid)
    es_state, es_error, es_index_kept = _es_reflect_state(es_attempts, running_progress)
    # 通知（ベクトルの無いチャンクなど）は「今の ES の状態」を表す。足し直しだけで終わる更新は反映済みの印（`published_at`）を持たないので、
    # 反映済みの run ではなく、直近の索引成功または補充の記録から読む。補充後の残件が不明なら古い件数を出さない。
    es_notice_stage = next((a for a in es_attempts
                            if (a.get("available") is True and not a.get("error"))
                            or a.get("error") in failure_reasons.VECTOR_FILL_ERRORS), None)
    return {"graph_nodes": graph_nodes, "graph_edges": graph_edges, "es_chunks": es_chunks,
            "es_state": es_state, "es_error": es_error, "es_index_kept": es_index_kept,
            "flag_counts": flag_counts, "es_notice_stage": es_notice_stage,
            "last_run_id": (last or {}).get("id"),
            "last_completed_at": store.get_latest_completed_run_at(wid),
            "prior_failure": prior_failure,
            "last_run_status": last_status, "last_run_warnings": warns,
            "last_run_interrupted": last_status == "failed" and snap.get("interrupted") is True,
            "unfinished": store.unfinished_state(wid),
            "last_run_blocked": blocked,
            "last_run_flags_total": flags_total, "last_run_flags_truncated": flags_truncated,
            "failed_files": failed_files if isinstance(failed_files, dict) else None,
            "partial_extraction_suspected": partial if isinstance(partial, dict) else None,
            "stage_summary": stage_summary,
            "running_progress": running_progress}


# 同じ資料フォルダの `_run_state` をプロセス内で覚える秒数（複数のタブ・利用者からの定期的な問い合わせで使い回す）。
# 取り込みの進み具合（`running_progress`）もこの秒数以内の古さで返る。この Web アプリ自身が受け付けた操作（`_dispatch`・変更操作の直後）では捨てて、すぐ新しい値を返す。
_RUN_STATE_TTL_SEC = 5.0
_run_state_cache: dict[str, tuple[float, dict]] = {}
_run_state_locks: dict[str, threading.Lock] = {}
_run_state_guard = threading.Lock()


def _run_state_forget(wid: str) -> None:
    with _run_state_guard:
        _run_state_cache.pop(wid, None)


def _run_state_cached(wid: str) -> dict:
    """`_run_state` を `_RUN_STATE_TTL_SEC` だけ覚えて返す。同時の問い合わせは 1 本だけ DB へ行き、残りはその結果を待って使う。例外は覚えない。"""
    with _run_state_guard:
        hit = _run_state_cache.get(wid)
        if hit and time.monotonic() - hit[0] < _RUN_STATE_TTL_SEC:
            return hit[1]
        lock = _run_state_locks.setdefault(wid, threading.Lock())
    with lock:
        with _run_state_guard:
            hit = _run_state_cache.get(wid)
            if hit and time.monotonic() - hit[0] < _RUN_STATE_TTL_SEC:
                return hit[1]
        started = time.monotonic()
        state = _run_state(wid)
        with _run_state_guard:
            _run_state_cache[wid] = (started, state)
        return state


_ES_PROGRESS_STAGE = "es_index"


def _es_reflect_state(attempts, running_progress) -> tuple[str, str | None, bool | None]:
    """ES 段の記録（新しい順の `es` 一覧・新しい ES 照会はしない）から (es_state, es_error, es_index_kept)。
    es_state: reflecting（ES の段の実行中）／ok／failed／unavailable（接続できない）／unknown。
    es_index_kept は failed のとき、旧索引があったと記録で確かめられ、かつ失敗が旧索引に触れる前の
    ものだけ true。"""
    if isinstance(running_progress, dict) and running_progress.get("stage") == _ES_PROGRESS_STAGE:
        return "reflecting", None, None
    latest = attempts[0] if attempts else None
    if not isinstance(latest, dict):
        return "unknown", None, None
    err = latest.get("error")
    if err:
        key = err if isinstance(err, str) else ""
        kept = key in ES_ERRORS_OLD_INDEX_KEPT and old_index_kept(attempts[1:])
        return "failed", es_error_text(key, latest), kept
    if latest.get("available") is True:
        return "ok", None, None
    if latest.get("available") is False:
        return "unavailable", None, None
    return "unknown", None, None


def _ingest_summary_after_mutation(wid: str) -> dict:
    """変更操作（register/refresh/rebind/extract/concepts/recount 等）の直後に呼ぶ `_ingest_summary` ラッパー。行を取り直してから渡す。DB 例外は 503 に変換する（全ゼロへ縮退しない）。"""
    _run_state_forget(wid)
    try:
        row = store.get_world(wid) or {}
        return _ingest_summary(wid, row)
    except Exception as e:
        raise HTTPException(503, base._INGEST_UNAVAILABLE_MESSAGE) from e
