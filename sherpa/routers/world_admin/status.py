"""取り込み状況と件数の数え直し（`GET /worlds/{wid}/status`・`POST /worlds/{wid}/recount`）。"""
from __future__ import annotations

import stat
from pathlib import Path

import psycopg
from fastapi import HTTPException, Request

from sherpa import corpus_docs, store, text_encoding, worlds
from sherpa.ingest import ocr_engine, ocr_switch, resolve_settings
from sherpa.api_models import folders
from sherpa.store import ocr_remaining

from . import base, run_summary


@base.worlds_router.get("/worlds/{wid}/status", tags=["資料フォルダ(World)管理"], response_model=folders.WorldStatusResponse)
def world_status(wid: str, request: Request):
    """資料フォルダの取り込み状況（読み取り専用）。何件インデックスされ、何が未対応で、グラフに何ノード出来たかを返す。
    参照元の到達確認は、登録された `root_path` への `stat(follow_symlinks=False)` 1 回と `stat.S_ISDIR` だけで行う（status はフォルダを歩かない）。
    """
    base._require_admin(base._current_user(request))
    if not base.valid_world(wid):
        raise HTTPException(422, "不正な識別子")
    try:
        row = store.get_world_status_row(wid)
    except Exception as e:
        raise HTTPException(503, base._INGEST_UNAVAILABLE_MESSAGE) from e
    if not row:
        raise HTTPException(404, "資料フォルダが見つかりません")
    try:
        st = Path(row["root_path"]).stat(follow_symlinks=False)
        source_reachable = stat.S_ISDIR(st.st_mode)
    except OSError:
        source_reachable = False
    try:
        summary = run_summary._ingest_summary(wid, row, run_summary._run_state_cached(wid))
    except Exception as e:
        raise HTTPException(503, base._INGEST_UNAVAILABLE_MESSAGE) from e
    if not source_reachable:
        for action, state in summary["actions"].items():
            if action != "delete" and state["allowed"]:
                state.update(allowed=False, reason="参照元フォルダへの接続を確認してください。")
    return {"ok": True, "source_reachable": source_reachable, "world_id": wid, "label": row.get("label"), "root_path": row.get("root_path"),
            "last_synced_at": str(row["last_synced_at"]) if row.get("last_synced_at") else None,
            "resolve_settings_pending": resolve_settings.pending(row),
            "ocr_remaining": _ocr_remaining(wid),
            **summary}


def _ocr_remaining(wid: str) -> dict:
    """OCR の残りの件数と、かかる時間の見込み。数え損ねたら `counted=False` だけを返す（状況の応答全体は落とさない）。"""
    try:
        return ocr_remaining.summary(wid, ocr_engine.profile_hash(), enabled=ocr_switch.enabled())
    except Exception:
        base._log.warning("OCR の残りを数えられませんでした wid=%s", wid, exc_info=True)
        return {"counted": False}


@base.worlds_router.post("/worlds/{wid}/recount", tags=["資料フォルダ(World)管理"], response_model=folders.WorldRecountResponse)
def world_recount(wid: str, request: Request):
    """取り込み集計を明示的にやり直す（唯一の明示的な実走査）。
    `GET /worlds/{wid}/status` はキャッシュを読むだけなので、件数をまだ確認していない world や手動でファイルを触った world を最新化したいときに呼ぶ。参照元フォルダを 1 回走査して集計を更新するだけで、グラフ/台帳/ES には触れない。走査中に取り込み・付け替えが入って世代が変わっていたら 409 で終え（再試行しない）、参照元が消失・置換された場合や走査自体の失敗は 503 とし、集計結果を保存しない。
    """
    base._require_admin(base._current_user(request))
    if not base.valid_world(wid):
        raise HTTPException(422, "不正な識別子")
    try:
        # ① 短いロックで binding と世代を読む
        with store.world_lock(wid, timeout_ms=base._EXTRACT_LOCK_TIMEOUT_MS):
            row = store.get_world(wid)
            if not row:
                raise HTTPException(404, "資料フォルダが見つかりません")
            if not worlds.world_dir(wid):
                raise HTTPException(503, "参照元フォルダにアクセスできません")
            root_path, sig = row["root_path"], row.get("last_sig")
            created_at, updated_at = row.get("created_at"), row.get("updated_at")
            last_synced_at = row.get("last_synced_at")
            last_scan_report_at = row.get("last_scan_report_at")
        # ② ロック外で root を固定して走査する（走査中に排他ロックを持たない）
        pre_stat = Path(root_path).lstat()
        if not stat.S_ISDIR(pre_stat.st_mode):
            raise HTTPException(503, "参照元フォルダにアクセスできません")
        with worlds.pin_world_root(wid, root_path):
            report = text_encoding.stamp_detect_version(corpus_docs.scan_report(wid))
        post_stat = Path(root_path).lstat()
        if not stat.S_ISDIR(post_stat.st_mode):
            raise HTTPException(503, "走査中に参照元フォルダが変化しました。もう一度お試しください")
        if (pre_stat.st_dev, pre_stat.st_ino) != (post_stat.st_dev, post_stat.st_ino):
            raise HTTPException(503, "走査中に参照元フォルダが変化しました。もう一度お試しください")
        # ③ 短いロックで世代が変わっていない場合だけ保存する
        with store.world_lock(wid, timeout_ms=base._EXTRACT_LOCK_TIMEOUT_MS):
            if not store.set_scan_report_if_unchanged(
                    wid, report, expected_root_path=root_path, expected_sig=sig,
                    expected_created_at=created_at, expected_updated_at=updated_at,
                    expected_last_synced_at=last_synced_at,
                    expected_last_scan_report_at=last_scan_report_at):
                raise HTTPException(409, "他の取り込み処理と競合しました。もう一度お試しください")
    except HTTPException:
        raise
    except psycopg.errors.LockNotAvailable as e:
        raise HTTPException(409, "他の取り込み処理と競合しています。しばらくしてから再試行してください") from e
    except Exception as e:
        raise HTTPException(503, f"集計に失敗しました: {e.__class__.__name__}") from e
    return {"ok": True, "world_id": wid, **run_summary._ingest_summary_after_mutation(wid)}
