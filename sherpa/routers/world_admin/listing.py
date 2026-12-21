"""選べる資料フォルダ・フォルダ選択・登録済みの一覧（`GET /world-options`・`GET /fs/list`・`GET /worlds`）。"""
from __future__ import annotations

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

def _subdirs(d: Path) -> list:
    try:
        entries = sorted(d.iterdir())
    except OSError:
        return []
    out = []
    for x in entries:
        try:  # 1 件の権限エラー（Windows システムファイル等）で一覧全体を止めない。
            if x.is_dir() and not x.is_symlink():
                out.append({"name": x.name, "path": str(x)})
        except OSError:
            continue
    return out


@base.worlds_router.get("/fs/list", tags=["資料フォルダ(World)管理"], response_model=folders.FsListResponse)
def fs_list(request: Request, path: str = Query("")):
    """フォルダ一覧（エクスプローラー用・読み取り専用）。許可ルート（既定 `/mnt`）配下のサブフォルダだけ返す。
    `path` 空＝許可ルートの直下。ディレクトリ名のみを走査し、許可ルート外は 403。ホストファイルシステムの閲覧は取り込み管理操作のため admin 必須。
    """
    base._require_admin(base._current_user(request))
    roots = base._browse_roots()
    if not path:  # トップ＝各ルート直下（例 /mnt/c, /mnt/d…）。
        entries = []
        for r in roots:
            if r.is_dir():
                entries += _subdirs(r)
        return {"path": "", "parent": None, "entries": entries}
    p = Path(path)
    if ".." in p.parts or not base._under_roots(p, roots):
        raise HTTPException(403, "そのフォルダは選べません（許可された範囲外）")
    rp = p.resolve()
    if rp.is_symlink() or not rp.is_dir():
        raise HTTPException(404, "フォルダが見つかりません")
    parent = rp.parent
    return {"path": str(rp),
            "parent": str(parent) if base._under_roots(parent, roots) else None,
            "entries": _subdirs(rp)}


@base.worlds_router.get("/worlds", tags=["資料フォルダ(World)管理"], response_model=folders.WorldsListResponse)
def worlds_list(request: Request):
    """登録済みの資料フォルダ一覧（参照元バインド付き・管理用）。"""
    base._require_admin(base._current_user(request))
    return {"worlds": [base._public_world(r) for r in store.list_worlds_db()]}
