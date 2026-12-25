"""取り込みのやり直し・稼働状況・実行履歴（`POST /ingest/rerun`・`GET /ingest/workers`・`GET /ingest/runs`）。"""
from __future__ import annotations

from fastapi import HTTPException, Query, Request

from sherpa import store
from sherpa.ingest import worker_status
from sherpa.routers.ingest_messages import last_failure_message as _last_failure_message
from sherpa.api_models import folders

from . import base, models, run_summary, dispatch


@base.ingest_runs_router.post("/ingest/rerun", tags=["資料フォルダ(World)管理"],
                              response_model=folders.WorldIngestAcceptedResponse, status_code=202)
def ingest_rerun(req: models.RerunReq, request: Request):
    """取り込みのやり直しを即受付する（背景実行）。world 全体のクリーン rebuild（台帳＋グラフ反映）。多重クリックは既存 run へ合流する。"""
    base._require_admin(base._current_user(request))
    w = base._resolve_world(req.world)
    if not base.valid_world(w):
        raise HTTPException(422, "不正な world ID")
    fp = base._fingerprint({})
    run_id, joined = dispatch._dispatch(w, "rerun", fp)
    return {"ok": True, "world_id": w, "run_id": run_id, "joined": joined,
            "note": "既存の再取り込みに合流しました。" if joined
                    else "受け付けました。状況は取り込み状況でご確認ください。"}


@base.ingest_runs_router.get("/ingest/workers", tags=["資料フォルダ(World)管理"])
def ingest_workers_status(request: Request):
    """取り込みと画像文字読み取りの稼働状況（管理者のみ）。画面上部へ出す平文のお知らせを返す。"""
    base._require_admin(base._current_user(request))
    try:
        result = worker_status.snapshot()
    except Exception as e:
        raise HTTPException(503, base._INGEST_UNAVAILABLE_MESSAGE) from e
    try:
        from sherpa.ingest import ocr_engine, ocr_switch; from sherpa.ingest.derived import ocr_routes
        from sherpa.store import ocr_jobs
        if not ocr_routes.ocr_enabled():
            kept = ("環境変数で止めると次の同期で読み取り済みの文字も検索から外れます" if ocr_switch.env_override() is False
                    else "これまでに読み取った分は残っています")
            result["ocr_message"] = f"OCR は止めています（これから取り込む画像の中の文字は検索に入りません。{kept}）"
        else:
            ocr = ocr_jobs.worker_availability_summary(ocr_engine.profile_hash())
            result["ocr_message"] = None if ocr.get("available") else (
                "画像の中の文字を読む処理が動いていません。検索には、すでに読み取れた内容だけが使われます")
            if ocr.get("unavailable_reason") == "samples_only":
                result["ocr_message"] = "OCR は見本専用です。資料登録後に make up を実行してください。"
    except Exception:
        result["ocr_message"] = "画像の中の文字を読む処理の状態を確認できませんでした"
    return result


@base.ingest_runs_router.get("/ingest/runs", tags=["資料フォルダ(World)管理"])
def ingest_runs_list(request: Request, world: str | None = Query(None)):
    """取り込み実行履歴（world 指定で絞り込み可・未指定＝全件）。"""
    base._require_admin(base._current_user(request))
    # 絞り込みは None=全件なので既定 world に落とさない（`_resolve_world` は使わない）。
    w = world
    if w is not None and not base.valid_world(w):
        raise HTTPException(422, "不正な world ID")
    runs = []
    for r in store.list_ingest_runs(w):
        snap = r.get("extraction_snapshot")
        flags = snap.get("flags") if isinstance(snap, dict) else None
        warns, blocked = run_summary._warns_and_blocked(flags[:base._STATUS_FLAGS_LIMIT] if isinstance(flags, list) else [])
        runs.append({**r, "failure_message": _last_failure_message(r.get("status"), warns, blocked)})
    return {"world": w, "runs": runs}
