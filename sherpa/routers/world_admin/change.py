"""参照先の変更・更新・規則版の再生成・再変換・削除の受付（`/worlds/{wid}/rebind`・`refresh`・`rag_regenerate_rules`・`reconvert`・`DELETE /worlds/{wid}`）。"""
from __future__ import annotations

from fastapi import BackgroundTasks, HTTPException, Request

from sherpa.embedding_choice import Choice
from sherpa import disk_estimate, doc_ledger, store, world_admin_service, worlds
from sherpa.routers.ingest_messages import refuse_while_unfinished
from sherpa.api_models import folders

from . import base, models, dispatch


@base.worlds_router.post("/worlds/{wid}/rebind", tags=["資料フォルダ(World)管理"],
                         response_model=folders.WorldIngestAcceptedResponse, status_code=202)
def world_rebind(wid: str, req: models.RebindReq, request: Request):
    """参照先パス変更を即受付する（背景実行）。その world を全削除して新パスから作り直す（他 world は無傷。取り込みに失敗したら旧状態への復元を試みるが、復元にも失敗した場合は旧状態を保証しない）。
    受付前に登録有無（404）と参照先パスの実在性（フォルダであること）を同期に検証し、単純な誤入力は 422 で即返す。多重クリック（同じ path/label）は既存 run へ合流、異なる path/label は 409。
    """
    base._require_admin(base._current_user(request))
    try:
        world_admin_service.ensure_registered(wid)
        world_admin_service.resolve_root(req.path)  # 同期の実在性検証（stat＋S_ISDIR）。
    except world_admin_service.WorldAdminError as exc:
        raise base._world_admin_http_error(exc) from exc

    fp = base._fingerprint({"path": req.path, "label": req.label})
    run_id, joined = dispatch._dispatch(wid, "rebind", fp, {"path": req.path, "label": req.label})
    return {"ok": True, "world_id": wid, "run_id": run_id, "joined": joined,
            "note": "既存の参照先変更処理に合流しました。" if joined
                    else "受け付けました。状況は取り込み状況でご確認ください。"}


@base.worlds_router.post("/worlds/{wid}/refresh", tags=["資料フォルダ(World)管理"],
                         response_model=folders.WorldIngestAcceptedResponse, status_code=202)
def world_refresh(wid: str, request: Request, embedding: Choice = "normal", confirm_cost: bool = False):
    """「今すぐ取り込み直す」を即受付する（背景実行）。変更があったときだけ再取り込みする（変更検知・即反映）。多重クリックは既存 run へ合流する。"""
    base._require_admin(base._current_user(request))
    row = store.get_world(wid)
    if not row:
        raise HTTPException(404, "資料フォルダが見つかりません")

    if embedding == "fill" and not confirm_cost:
        raise HTTPException(422, "埋め込みの費用を確認してください。")
    payload = {"embedding": embedding} if embedding != "normal" else {}
    if embedding == "normal" and confirm_cost:
        payload["confirm_cost"] = True
    run_id, joined = dispatch._dispatch(wid, "refresh", base._fingerprint(payload), payload)
    if not joined and embedding != "fill":
        disk_estimate.log_start("refresh", row["root_path"], wid)
    return {"ok": True, "world_id": wid, "run_id": run_id, "joined": joined,
            "note": "既存の更新に合流しました。" if joined
                    else "受け付けました。状況は取り込み状況でご確認ください。"}


@base.worlds_router.post("/worlds/{wid}/rag_regenerate_rules", tags=["資料フォルダ(World)管理"],
                         response_model=folders.WorldIngestAcceptedResponse, status_code=202)
def world_rag_regenerate_rules(wid: str, request: Request):
    """rag.md の LLM 成形を一掃し規則版へ作り直すことを即受付する（管理者の明示操作・背景実行）。監査要件等で LLM 出力を今すぐ一掃したいときに使う。
    LLM 成形の既定トグル（`rag_llm_render`）自体は変えない（トグルが ON のままなら次回の後追いパスが再び LLM 成形を試みうる。恒久的に止めるにはトグルも OFF にする）。
    """
    base._require_admin(base._current_user(request))
    if not store.get_world(wid):
        raise HTTPException(404, "資料フォルダが見つかりません")
    if not worlds.world_dir(wid):
        raise HTTPException(503, "参照元フォルダにアクセスできません")
    refuse_while_unfinished(wid, "rag_regenerate_rules")

    fp = base._fingerprint({})
    run_id, joined = dispatch._dispatch(wid, "rag_regenerate_rules", fp)
    return {"ok": True, "world_id": wid, "run_id": run_id, "joined": joined,
            "note": "既存の再生成に合流しました。" if joined
                    else "受け付けました。状況は取り込み状況でご確認ください。"}


@base.worlds_router.post("/worlds/{wid}/reconvert", tags=["資料フォルダ(World)管理"],
                         response_model=folders.WorldIngestAcceptedResponse, status_code=202)
def world_reconvert(wid: str, req: models.ReconvertReq, request: Request):
    """失敗した資料を 1 ファイルだけ変換し直すことを即受付する（失敗一覧の「再変換」ボタン・背景実行）。
    受付前に資料フォルダ（404）・参照元（503）・原本（404）・変換の対象か（422）・失敗の一覧にあるか（無ければ 409）を確かめる。同じファイルの多重クリックは既存 run へ合流し、
    同じ資料フォルダで別の処理（取り込み・更新・別のファイルの再変換など）が実行中なら 409。進み具合は `GET /worlds/{wid}/status` で確認する。
    設計: docs/design/rag.md「失敗した資料のやり直し」
    """
    u = base._current_user(request)
    base._require_admin(u)
    if not base.valid_world(wid):
        raise HTTPException(422, "不正な識別子")
    try:
        row = store.get_world(wid)
    except Exception as e:
        raise HTTPException(503, base._INGEST_UNAVAILABLE_MESSAGE) from e
    if not row:
        raise HTTPException(404, "資料フォルダが見つかりません")
    if not worlds.world_dir(wid):
        raise HTTPException(503, "参照元フォルダにアクセスできません")
    rp = doc_ledger.original_path(req.rel, wid)
    if not rp:
        raise HTTPException(404, "対象ファイルが見つかりません")
    from sherpa.ingest.derived import publish
    if not publish.is_conversion_target(rp):
        raise HTTPException(422, "変換の対象ではないファイルです")
    try:
        failed = {r["rel"] for r in store.list_failed_docs(wid)} | set(store.unfinished_docs(wid))
    except Exception as e:
        raise HTTPException(503, base._INGEST_UNAVAILABLE_MESSAGE) from e
    if req.rel not in failed:
        raise HTTPException(409, "失敗の一覧にない資料です。一覧を読み直してください")
    refuse_while_unfinished(wid, "reconvert", req.rel)

    run_id, joined = dispatch._dispatch(wid, "reconvert", base._fingerprint({"rel": req.rel}),
                               {"rel": req.rel, "uid": u["uid"] if u else None},
                               initial_progress={**base._initial_progress(), "rel": req.rel})
    return {"ok": True, "world_id": wid, "run_id": run_id, "joined": joined,
            "note": "このファイルの再変換に合流しました。" if joined
                    else "受け付けました。このファイルだけを変換し直しています。"}


@base.worlds_router.delete("/worlds/{wid}", tags=["資料フォルダ(World)管理"],
                           response_model=folders.WorldIngestAcceptedResponse, status_code=202)
def world_delete(wid: str, request: Request):
    """world の削除を即受付する（背景実行）。派生物の削除＋レジストリ削除は背景で完走する。
    受付前に登録有無（404/422）と監査の記録だけを確定する（監査を記録できなければ削除を開始しない）。多重クリックは既存の削除 run の `run_id` へ合流する。削除が完了すると world が消え、以後の `GET /worlds/{wid}/status` は 404（一覧からも消える）。グラフの削除に失敗した場合は world を残し、削除 run を `failed` で終える。
    """
    u = base._current_user(request)
    base._require_admin(u)
    try:
        world_admin_service.ensure_registered(wid)  # 監査を書く前に 404/422 を確定させる。
    except world_admin_service.WorldAdminError as exc:
        raise base._world_admin_http_error(exc) from exc
    # 破壊的削除は fail-closed の pre-event を先に記録する（記録できなければ削除しない）。
    try:
        store.audit(u["uid"] if u else None, "world.delete_requested", "world", f"world:{wid}",
                    outcome="success", severity="critical")
    except Exception:
        base._log.critical("audit write failed for world.delete_requested – fail-closed (削除中止)")
        raise HTTPException(500, "監査ログの記録に失敗しました（fail-closed・削除中止）")

    fp = base._fingerprint({})
    run_id, joined = dispatch._dispatch(wid, "delete", fp, {"uid": u["uid"] if u else None})
    return {"ok": True, "world_id": wid, "run_id": run_id, "joined": joined,
            "note": "既存の削除処理に合流しました。" if joined
                    else "受け付けました。削除が完了すると一覧から消えます。"}


@base.worlds_router.get("/worlds/{wid}/graph-rebuild", tags=["資料フォルダ(World)管理"],
                        response_model=folders.GraphRebuildResponse)
def graph_rebuild_status(wid: str, request: Request):
    from sherpa.ingest import graph_rebuild
    base._require_admin(base._current_user(request))
    if not store.get_world_root(wid):
        raise HTTPException(404, "資料フォルダが見つかりません")
    return graph_rebuild.latest(wid)


@base.worlds_router.post("/worlds/{wid}/graph-rebuild", tags=["資料フォルダ(World)管理"],
                         response_model=folders.GraphRebuildResponse, status_code=202)
def graph_rebuild_start(wid: str, request: Request, background_tasks: BackgroundTasks,
                        req: folders.GraphRebuildRequest | None = None):
    from sherpa.ingest import graph_rebuild
    user = base._require_admin(base._current_user(request))
    if not store.get_world_root(wid):
        raise HTTPException(404, "資料フォルダが見つかりません")
    return graph_rebuild.start(wid, user["uid"], background_tasks,
                               req.current_id if req else None, req.request_id if req else None)


@base.worlds_router.get("/worlds/{wid}/source-recheck", tags=["資料フォルダ(World)管理"],
                        response_model=folders.SourceRecheckResponse)
def source_recheck_status(wid: str, request: Request):
    from sherpa.publication import recheck
    base._require_admin(base._current_user(request))
    if not base.valid_world(wid) or not store.get_world_root(wid):
        raise HTTPException(404, "資料フォルダが見つかりません")
    return recheck.latest(wid)


@base.worlds_router.post("/worlds/{wid}/source-recheck", tags=["資料フォルダ(World)管理"],
                         response_model=folders.SourceRecheckResponse, status_code=202)
def source_recheck_start(wid: str, req: folders.SourceRecheckRequest, request: Request, background_tasks: BackgroundTasks):
    from sherpa.publication import recheck
    user = base._require_admin(base._current_user(request))
    if not base.valid_world(wid) or not store.get_world_root(wid):
        raise HTTPException(404, "資料フォルダが見つかりません")
    return recheck.start(wid, user["uid"], req.token, background_tasks)
