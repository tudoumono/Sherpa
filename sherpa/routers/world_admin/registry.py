"""登録・差分・ディスクの見積もり・ファイルの状態（`POST /worlds`・`/worlds/diff`・`/worlds/disk-estimate`・`/worlds/{wid}/file-state`）。"""
from __future__ import annotations

from pathlib import Path

from fastapi import HTTPException, Request

from sherpa import disk_estimate, file_state, store, world_admin_service
from sherpa.api_models import folders
from sherpa.publication import updates

from . import base, models, dispatch


@base.worlds_router.post("/worlds", tags=["資料フォルダ(World)管理"], response_model=folders.WorldIngestAcceptedResponse,
                         status_code=202)
def world_create(req: models.WorldReq, request: Request, defer_embedding: bool = False):
    """資料フォルダを登録して取り込む（冪等・即受付し、取り込みは背景で継続する）。
    未登録→登録＋取り込み、登録済み（同一フォルダ）→登録はスキップして変更検知で再取り込み。受付応答の `world_id` は同期で確定する。多重クリックは既存 run の `run_id` へ合流する（`joined=True`）。
    登録元フォルダは全体で 1 本に限られ、別フォルダの競合登録や既存 world の横取りは原則として受付前に 409 になる（ごく短い窓で競合した場合は、受付後に背景で failed になりうる）。
    """
    base._require_admin(base._current_user(request))
    try:
        root = world_admin_service.resolve_root(req.path)
    except world_admin_service.WorldAdminError as exc:
        raise base._world_admin_http_error(exc) from exc
    existing = store.world_by_root(root)
    extra_registry_keys: tuple[str, ...] = ()
    if existing:
        wid = existing["world_id"]
        if req.world_id and req.world_id != wid:
            raise base._world_admin_http_error(world_admin_service.WorldAdminConflictError(
                f"そのフォルダは既に '{wid}' に登録済みです（別IDでの登録不可）"))
    else:
        try:
            registered = store.list_worlds_db()
        except Exception as exc:
            raise base._world_admin_http_error(world_admin_service.WorldAdminUnavailableError(
                "資料フォルダの登録情報を取得できません")) from exc
        if registered:
            raise base._world_admin_http_error(world_admin_service.WorldAdminConflictError(
                "資料フォルダは1本だけ登録できます。"
                "別のフォルダに変更する場合は、先に登録済みのフォルダを削除してください。"))
        if defer_embedding:
            try:
                updates.refuse_deferred_register(store._read_system_settings_fresh())
            except updates.RegisterRefused as exc:
                raise HTTPException(409, str(exc)) from exc
        if req.world_id:
            if not base.valid_world(req.world_id):
                raise HTTPException(422, "不正な識別子")
            wid = req.world_id
        else:
            try:
                wid = world_admin_service.generate_world_id(req.label or Path(root).name, root)
            except world_admin_service.WorldAdminError as exc:
                raise base._world_admin_http_error(exc) from exc
        # 未登録 root＝新規登録の枠を巡る仲裁。`wid` にこのキーを別名として追加する（置き換えない）。
        extra_registry_keys = (base._NEW_WORLD_REGISTRY_KEY,)

    display_label = req.label or Path(root).name

    choice = {"embedding": "defer"} if defer_embedding else {}
    fp = base._fingerprint({"root": root, "label": display_label, "world_id": wid, **choice})
    # `world_id=wid`（受付時に確定した値）・`root=root`（canonical・再解決しない）を渡し、受付応答の判断に使った値と実際に登録される値を一致させる。
    run_id, joined = dispatch._dispatch(wid, "register", fp, {"path": req.path, "label": req.label, "root": root, **choice},
                               extra_registry_keys=extra_registry_keys)
    if not joined:
        disk_estimate.log_start("register", root, wid if existing else None)
    return {"ok": True, "world_id": wid, "run_id": run_id, "joined": joined,
            "note": "既存の取り込みに合流しました。" if joined
                    else "受け付けました。状況は取り込み状況でご確認ください。"}


@base.worlds_router.post("/worlds/diff", tags=["資料フォルダ(World)管理"], response_model=folders.WorldDiffResponse)
def world_diff_path(req: models.DiffReq, request: Request):
    """差分チェック（読み取り専用・登録しない）。選んだフォルダの現状と取り込み済みを比較し、追加/削除/変更を返す。未登録フォルダなら全ファイルが「追加」（登録したら入る件数のプレビュー）。グラフ/台帳/ES には書かない。"""
    base._require_admin(base._current_user(request))
    try:
        return {"ok": True, **world_admin_service.diff_path(req.path)}
    except world_admin_service.WorldAdminError as exc:
        raise base._world_admin_http_error(exc) from exc


@base.worlds_router.post("/worlds/disk-estimate", tags=["資料フォルダ(World)管理"])
def world_disk_estimate(req: models.DiskEstimateReq, request: Request):
    """登録・更新を始める前の、ディスクの必要量と空きの見積もり（読み取り専用・警告のためだけで取り込みは止めない）。
    原本を数えるのは背景で行い、数え中は `state="counting"`（`scanned`＝数えた件数）を返す。画面は同じ依頼を数秒おきに繰り返して結果（`state="ready"`）を取りに来る。
    `world_id` があれば登録済みの資料フォルダの更新前、無ければ `path` のフォルダの登録前（登録済みのフォルダなら更新前として扱う）。
    設計: docs/design/operations.md「取り込み前のディスク容量の見積もり」
    """
    base._require_admin(base._current_user(request))
    wid = req.world_id
    if wid:
        if not base.valid_world(wid):
            raise HTTPException(422, "不正な識別子")
        row = store.get_world(wid)
        if not row:
            raise HTTPException(404, "資料フォルダが見つかりません")
        root = row["root_path"]
    else:
        try:
            root = world_admin_service.resolve_root(req.path or "")
        except world_admin_service.WorldAdminError as exc:
            raise base._world_admin_http_error(exc) from exc
        existing = store.world_by_root(root)
        wid = existing["world_id"] if existing else None
    return disk_estimate.request_estimate(root, wid)


@base.worlds_router.post("/worlds/{wid}/file-state", tags=["資料フォルダ(World)管理"])
def world_file_state(wid: str, request: Request, req: models.FileStateReq | None = None):
    """ファイルの状態を更新する（管理者のみ）。フォルダを背景で歩き、増えたファイルを台帳へ「一部使えます」で足し、なくなったファイルの行を消す。内容が変わったファイルは件数と名前を返すだけで台帳を書かない。
    歩いている間は `state="scanning"`（`scanned`＝確認した件数）を返す。画面は同じ依頼を数秒おきに繰り返して結果（`state="ready"`）を取る。`start=true` は終わった結果を捨てて新しく始める。
    取り込み中・一度も取り込みが終わっていない・前回の明細が無いとき、および書く直前に取り込みや付け替えで世代が変わっていたときは 409（書かない）。
    設計: docs/design/scope.md「ファイルの状態を更新」
    """
    base._require_admin(base._current_user(request))
    if not base.valid_world(wid):
        raise HTTPException(422, "不正な識別子")
    try:
        snap = file_state.request(wid, start=bool(req and req.start))
    except file_state.FileStateError as e:
        raise HTTPException(e.status, e.message) from e
    if snap["state"] == "conflict":
        raise HTTPException(409, snap["message"])
    return snap
