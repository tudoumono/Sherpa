"""選べる資料フォルダ・フォルダ選択・登録済みの一覧（`GET /world-options`・`GET /fs/list`・`GET /worlds`）。"""
from __future__ import annotations

import stat
from pathlib import Path

from fastapi import HTTPException, Query, Request

from sherpa import store, worlds
from sherpa.api_models import folders

from . import base


@base.worlds_router.get("/world-options", tags=["資料フォルダ(World)管理"], response_model=folders.WorldOptionsResponse)
def world_options(request: Request):
    """選べる取込ディレクトリ（world）の一覧（チャットのセレクタ用）。1 つなら UI は隠す。ログインユーザー全員が使う（`/worlds` は admin 専用）。"""
    base._current_user(request)  # ログイン必須（auth 有効時）。
    names = worlds.discover_world_ids()
    return {"worlds": names, "labels": {n: worlds.world_label(n) for n in names}}


# フォルダ選択（サーバ側エクスプローラー・/mnt 等の許可ルート配下に限定）。`_browse_roots`/`_under_roots` は `sherpa.deps` にある。

def _subdirs(d: Path) -> tuple[list, bool]:
    out = []
    incomplete = False
    for x in sorted(d.iterdir()):
        try:
            if stat.S_ISDIR(x.lstat().st_mode):
                out.append({"name": x.name, "path": str(x)})
        except OSError:
            incomplete = True
    return out, incomplete


def _listing(paths, *, top=False):
    entries = []
    incomplete = False
    readable = False
    for path in paths:
        try:
            children, partial = _subdirs(path)
        except (FileNotFoundError, NotADirectoryError):
            if top:
                continue
            raise HTTPException(404, "フォルダが見つかりません") from None
        except PermissionError:
            if not top:
                raise HTTPException(403, "フォルダを読み取る権限がありません") from None
            incomplete = True
        except OSError:
            incomplete = True
        else:
            readable = True
            entries.extend(children)
            incomplete |= partial
    if not readable:
        raise HTTPException(503, "フォルダ一覧を取得できません。接続と読み取り権限を確認してください")
    return {"entries": entries, **({"incomplete": True} if incomplete else {})}


@base.worlds_router.get("/fs/list", tags=["資料フォルダ(World)管理"], response_model=folders.FsListResponse,
                        response_model_exclude_unset=True)
def fs_list(request: Request, path: str = Query("")):
    """フォルダ一覧（エクスプローラー用・読み取り専用）。許可ルート（既定 `/mnt`）配下のサブフォルダだけ返す。
    `path` 空＝許可ルートの直下。ディレクトリ名のみを走査し、許可ルート外は 403。ホストファイルシステムの閲覧は取り込み管理操作のため admin 必須。
    """
    base._require_admin(base._current_user(request))
    roots = base._browse_roots()
    if not path:
        return {"path": "", "parent": None, **_listing(roots, top=True)}
    p = Path(path)
    try:
        rp = p.resolve()
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(403, "フォルダの範囲を確認できません") from None
    if ".." in p.parts or not base._under_roots(rp, roots):
        raise HTTPException(403, "そのフォルダは選べません（許可された範囲外）")
    parent = rp.parent
    return {"path": str(rp),
            "parent": str(parent) if base._under_roots(parent, roots) else None,
            **_listing([rp])}


@base.worlds_router.get("/worlds", tags=["資料フォルダ(World)管理"], response_model=folders.WorldsListResponse,
                        response_model_exclude_unset=True)
def worlds_list(request: Request):
    """登録済みの資料フォルダ一覧（参照元バインド付き・管理用）。"""
    base._require_admin(base._current_user(request))
    rows = [base._public_world(r) for r in store.list_worlds_db()]
    if rows:
        return {"worlds": rows}
    from sherpa.publication import models

    try:
        settings = models.settings(None)
        target = {"endpoint": models.display_endpoint(settings), "model": settings.get("model")}
    except (ValueError, RuntimeError):
        target = None
    return {"worlds": [], "registration_embedding": target}
