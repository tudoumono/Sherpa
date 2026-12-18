"""取り込みのプレビュー（`GET /ingest/preview`・`GET /ingest/preview/graph`）。"""
from __future__ import annotations

from fastapi import HTTPException, Query, Request

from sherpa import path_rules

from . import base


@base.ingest_preview_router.get("/ingest/preview", tags=["資料フォルダ(World)管理"])
def ingest_preview(request: Request, world: str | None = Query(None, pattern=base._WORLD_PATTERN)):
    """取り込み・抽出プレビュー（読み取り専用）。資料の一覧（台帳から）・フォルダと、取り込みの記録の件数を返す。要素・関係は `GET /ingest/preview/graph`。world 世代の確認に失敗した場合は、握り潰さずログ付き 503 にする。"""
    base._require_admin(base._current_user(request))
    wid = base._resolve_world(world)
    try:
        out = base.build_preview(wid)
    except Exception as e:
        base._log.warning("取り込みプレビューの構築に失敗しました wid=%s", wid, exc_info=True)
        raise HTTPException(503, base._GRAPH_UNAVAILABLE_MESSAGE) from e
    # 表の印用。読み取りだけ（`GET /admin/path-rules` と違い設定を書き換えない）。読めないときは印を出さないだけで一覧は返す。
    try:
        out["path_rules"] = [{"path": r.path, "kind": r.kind, "outside_scope": r.outside_scope}
                             for r in path_rules.rules_for(wid).items]
    except Exception:
        base._log.warning("優先と除外の印を読めませんでした wid=%s", wid, exc_info=True)
        out["path_rules"] = None
    return out


@base.ingest_preview_router.get("/ingest/preview/graph", tags=["資料フォルダ(World)管理"])
def ingest_preview_graph(request: Request, world: str | None = Query(None, pattern=base._WORLD_PATTERN)):
    """資料フォルダのグラフ（要素・関係・件数）。画面が「関係を確認」を押したときだけ呼ぶ。取り込み中・一度も完了していない・資料が多い資料フォルダは組み立てず、`graph_note` に理由を返す。"""
    base._require_admin(base._current_user(request))
    wid = base._resolve_world(world)
    try:
        return base.build_preview_graph(wid)
    except Exception as e:
        base._log.warning("取り込みプレビューのグラフの構築に失敗しました wid=%s", wid, exc_info=True)
        raise HTTPException(503, base._GRAPH_UNAVAILABLE_MESSAGE) from e
