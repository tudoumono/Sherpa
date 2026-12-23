"""解決範囲の設定（`GET`/`PUT /worlds/{wid}/resolve-settings`）。"""
from __future__ import annotations

import copy

import psycopg
from fastapi import HTTPException, Request

from sherpa import doc_ledger, store, worlds
from sherpa.ingest import folder_corrections, resolve_settings
from sherpa.routers.folder_check import read_text_of
from sherpa.store import worlds as world_store
from sherpa.schemas_resolve import ResolveSettingsReq, WorldResolveSettingsResponse

from . import base, dispatch


def _resolve_settings_payload(wid: str, settings: dict, *, changed: bool, note: str) -> dict:
    """設定の応答。実在しない場所の警告は、資料フォルダの root とアーカイブ展開先を見て作る（読み取りのみ）。"""
    root = worlds.world_dir(wid)
    warnings = (resolve_settings.warnings_for(settings, root, worlds.archives_dir(wid)) if root
                else ["資料フォルダに接続できないため、場所が実在するかは確認できません"])
    return {"ok": True, "world_id": wid, **settings, "warnings": warnings, "changed": changed,
            "refresh_started": False, "note": note}


@base.worlds_router.get("/worlds/{wid}/resolve-settings", tags=["資料フォルダ(World)管理"],
                        response_model=WorldResolveSettingsResponse)
def world_resolve_settings_get(wid: str, request: Request):
    """資料フォルダの解決範囲の設定（COPY の取り込み元の場所・パスの別名）を返す（管理者のみ・読み取り専用）。"""
    base._require_admin(base._current_user(request))
    if not base.valid_world(wid):
        raise HTTPException(422, "不正な識別子")
    try:
        row = store.get_world(wid)
    except Exception as e:
        raise HTTPException(503, base._INGEST_UNAVAILABLE_MESSAGE) from e
    if not row:
        raise HTTPException(404, "資料フォルダが見つかりません")
    saved = resolve_settings.load(wid)
    return _resolve_settings_payload(wid, saved, changed=False, note="")


def _correct(wid, actor, change):
    row = store.get_world_status_row(wid)
    if not row:
        raise HTTPException(404, "登録フォルダが見つかりません")
    before = row.get("resolve_settings")
    if change.revision != resolve_settings.signature_material(before):
        raise HTTPException(409, "設定が変更されました。画面を更新してください")
    settings = {**resolve_settings.empty(), **copy.deepcopy(before or {})}
    corrections = settings.setdefault("corrections", {})
    if change.edge_key:
        edges = corrections.setdefault("edges", {})
        if change.exclude:
            graph = base.build_preview_graph(wid)
            edge = next((e for e in graph["relations"] if e.get("edge_key") == change.edge_key), None)
            if not edge or not edge.get("src_path") or not edge.get("dst_path"):
                raise HTTPException(409, "対象の関係を確認できません。画面を更新してください")
            edges[change.edge_key] = [edge["src_path"], edge["dst_path"], edge["type"]]
        else:
            edges.pop(change.edge_key, None)
        if not edges:
            corrections.pop("edges")
    elif change.boundary or change.period_path:
        rels = doc_ledger.ledger_rels(wid)
        if not rels:
            raise HTTPException(409, "取り込み台帳を確認できません")
        try:
            folder_corrections.update(corrections, change, rels, read_text_of(wid))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    elif change.project and change.period:
        parents = corrections.setdefault("parents", {})
        project = parents.setdefault(change.project, {})
        if change.auto:
            project.pop(change.period, None)
            if not project:
                parents.pop(change.project)
            if not parents:
                corrections.pop("parents")
        else:
            rels = doc_ledger.ledger_rels(wid)
            if not rels:
                raise HTTPException(409, "取り込み台帳を確認できません")
            project[change.period] = change.parent
            try:
                folder_corrections.recognize(rels, read_text_of(wid), corrections)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
    else:
        raise HTTPException(422, "補正する関係または期を指定してください")
    if not corrections:
        settings.pop("corrections")
    changed = resolve_settings.signature_material(settings) != change.revision
    if changed:
        settings["previous_corrections"] = resolve_settings.applied_corrections(row)
        if not world_store.save_folder_corrections(wid, actor, before, settings):
            raise HTTPException(409, "設定が変更されました。画面を更新してください")
    return _resolve_settings_payload(wid, settings, changed=changed,
                                     note="保存しました。次の取り込みで反映します。" if changed else "変更はありません。")


@base.worlds_router.put("/worlds/{wid}/resolve-settings", tags=["資料フォルダ(World)管理"],
                        response_model=WorldResolveSettingsResponse)
def world_resolve_settings_put(wid: str, req: ResolveSettingsReq, request: Request):
    """資料フォルダの解決範囲の設定を保存する（管理者のみ・監査対象）。内容は正規化して検証し、不正（空・「..」・別名の循環）は 422。
    実在しない場所は警告（`warnings`）として返し保存する。内容が変わったときは「今すぐ更新」と同じ経路で資料フォルダ全体の取り込み直しを起こす（別の処理が実行中なら `refresh_started=false`・更新待ち）。監査が書けなければ保存を取り消して 503。
    """
    u = base._current_user(request)
    base._require_admin(u)
    if not base.valid_world(wid):
        raise HTTPException(422, "不正な識別子")
    if req.correction is not None:
        if req.model_fields_set != {"correction"}:
            raise HTTPException(422, "補正とほかの設定は別々に保存してください")
        try:
            with store.world_lock(wid, timeout_ms=base._EXTRACT_LOCK_TIMEOUT_MS):
                return _correct(wid, u["uid"], req.correction)
        except psycopg.errors.LockNotAvailable as exc:
            raise HTTPException(409, "取り込みが終わってから保存してください") from exc
        except psycopg.Error as exc:
            raise HTTPException(503, base._INGEST_UNAVAILABLE_MESSAGE) from exc
    try:
        new = resolve_settings.normalize(req.model_dump(exclude={"correction"}))
    except resolve_settings.ResolveSettingsError as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        if not store.get_world(wid):
            raise HTTPException(404, "資料フォルダが見つかりません")
        old = resolve_settings.load(wid)
        if old.get("corrections"):
            new["corrections"] = old["corrections"]
        if old.get("corrections") or old.get("previous_corrections"):
            new["previous_corrections"] = resolve_settings.applied_corrections(store.get_world_status_row(wid))
        changed = resolve_settings.signature_material(old) != resolve_settings.signature_material(new)
        if changed and not store.set_resolve_settings(wid, None if resolve_settings.is_empty(new) else new):
            raise HTTPException(404, "資料フォルダが見つかりません")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(503, base._INGEST_UNAVAILABLE_MESSAGE) from e
    refresh_started = False
    if changed:
        def _restore() -> None:
            try:
                store.set_resolve_settings(wid, None if resolve_settings.is_empty(old) else old)
            except Exception:
                base._log.critical("resolve_settings restore failed world=%s", wid, exc_info=True)

        # ① 監査（書けなければ保存を取り消して失敗を返す＝他の管理操作と同じ fail-closed・取り込みは起動しない）
        try:
            store.audit(u["uid"] if u else None, "world.resolve_settings_updated", "world", f"world:{wid}",
                        detail={"world": wid, "before": old, "after": new}, outcome="success")
        except Exception as e:
            base._log.critical("audit write failed for world.resolve_settings_updated – restoring settings world=%s",
                          wid, exc_info=True)
            _restore()
            raise HTTPException(503, base._INGEST_UNAVAILABLE_MESSAGE) from e
        # ② 「今すぐ更新」と同じ経路・同じ排他で取り込み直しを起こす。待機扱いは別の処理が実行中（409）だけ。
        # それ以外の失敗（受付停止の 503 など）は保存を取り消し、戻したことを監査に残して同じ状態コードを返す
        try:
            payload = {"inherit_embedding": True}
            _run_id, joined = dispatch._dispatch(wid, "refresh", base._fingerprint(payload), payload)
            refresh_started = not joined
        except HTTPException as exc:
            if exc.status_code != 409:
                _restore()
                try:
                    store.audit(u["uid"] if u else None, "world.resolve_settings_reverted", "world", f"world:{wid}",
                                detail={"world": wid, "restored": old, "reason": exc.status_code}, outcome="failure")
                except Exception:
                    base._log.critical("audit write failed for world.resolve_settings_reverted world=%s", wid, exc_info=True)
                raise
    if not changed:
        note = "変更はありません。"
    elif refresh_started:
        note = "保存しました。資料フォルダを取り込み直しています（時間がかかります）。終わるまで検索の結果が古い設定のままの場合があります。"
    else:
        note = ("保存しました。別の処理が実行中のため、更新が必要な状態です。"
                "その処理が終わったら「更新」を押して取り込み直してください。")
    payload = _resolve_settings_payload(wid, new, changed=changed, note=note)
    payload["refresh_started"] = refresh_started
    return payload
