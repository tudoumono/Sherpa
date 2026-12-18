"""運営掲示板のエンドポイント（一覧・作成・部分更新・削除）。"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException, Query, Request
from pydantic import BaseModel

from sherpa import store
from sherpa.api_models import board

from . import base


_ANNOUNCEMENT_CATEGORIES = ("maintenance", "case", "notice")


class AnnouncementCreateReq(BaseModel):
    title: str
    body: str
    category: str = "notice"
    pinned: bool = False
    published: bool = True
    publish_at: str | None = None  # ISO 8601 文字列。省略/空文字＝今すぐ公開扱い（NULL）。
    expire_at: str | None = None  # ISO 8601 文字列。省略/空文字＝無期限掲載（NULL）。


class AnnouncementPatchReq(BaseModel):
    title: str | None = None
    body: str | None = None
    category: str | None = None
    pinned: bool | None = None
    published: bool | None = None
    # 書込専用キーと同じ扱い: 未指定(None)は変更しない・""は NULL へクリア・それ以外は ISO 8601 文字列として更新する。
    publish_at: str | None = None
    expire_at: str | None = None


# 運営掲示板（公開/削除タイマー）。

def _announcement_status(row: dict, now: datetime) -> str:
    """admin 向けの状態バッジ用: unpublished / scheduled（予約公開待ち）/ expired（掲載終了）/ active（公開中）。`now` は呼び出し側が 1 回だけ計算して渡す（一覧は同一 now で揃える）。"""
    if not row["published"]:
        return "unpublished"
    pub_at, exp_at = row.get("publish_at"), row.get("expire_at")
    if pub_at and pub_at > now:
        return "scheduled"
    if exp_at and exp_at <= now:
        return "expired"
    return "active"


def _announcement_out(row: dict, now: datetime) -> dict:
    return {
        "id": row["id"], "author_uid": row["author_uid"], "title": row["title"],
        "body": row["body"], "category": row["category"], "pinned": row["pinned"],
        "published": row["published"], "publish_at": row.get("publish_at"), "expire_at": row.get("expire_at"),
        "status": _announcement_status(row, now),
        "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


@base.extras_router.get("/announcements", tags=["運営掲示板"], response_model=board.AnnouncementsListResponse)
def announcements_list(request: Request, limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
                       include_unpublished: bool = Query(False)):
    """お知らせ一覧を返す（ログイン必須・既定は公開済みのみ・ピン留め優先→新着順）。`include_unpublished=true` は admin 専用（非 admin が指定すると 403）。"""
    u = base._current_user(request)  # ログイン必須（auth 有効時）。
    if include_unpublished:
        base._require_admin(u)
    rows = store.list_announcements(limit=limit, offset=offset, published_only=not include_unpublished)
    now = datetime.now(timezone.utc)  # 全行で同一の now を使う。
    return {"announcements": [_announcement_out(r, now) for r in rows]}


@base.extras_router.post("/admin/announcements", tags=["運営掲示板"], response_model=board.AnnouncementMutateResponse)
def announcement_create(req: AnnouncementCreateReq, request: Request):
    """お知らせを新規作成する（管理者のみ）。監査は fail-closed: 書けなければ作成を取り消して 500 を返す。"""
    u = base._current_user(request)
    base._require_admin(u)
    title = (req.title or "").strip()
    body = (req.body or "").strip()
    if not title:
        raise HTTPException(422, "タイトルは必須です")
    if not body:
        raise HTTPException(422, "本文は必須です")
    if req.category not in _ANNOUNCEMENT_CATEGORIES:
        raise HTTPException(422, "category は maintenance / case / notice のみ")
    publish_at = base._parse_announcement_dt(req.publish_at, "公開日時")
    expire_at = base._parse_announcement_dt(req.expire_at, "掲載終了日時")
    if publish_at and expire_at and publish_at > expire_at:
        raise HTTPException(422, "公開日時は掲載終了日時より前にしてください")
    row = store.create_announcement(u["uid"], title, body, category=req.category,
                                    pinned=req.pinned, published=req.published,
                                    publish_at=publish_at, expire_at=expire_at)
    try:
        store.audit(u["uid"], "announcement.created", "announcement", f"announcement:{row['id']}",
                    after_state={"title": title, "category": req.category, "published": req.published,
                                 "publish_at": publish_at.isoformat() if publish_at else None,
                                 "expire_at": expire_at.isoformat() if expire_at else None},
                    outcome="success", severity="info")
    except Exception:
        base._log.critical("audit write failed for announcement.created – deleting announcement %s (fail-closed)",
                      row["id"])
        try:
            store.delete_announcement(row["id"])
        except Exception:
            base._log.critical("compensating delete also failed for announcement %s – manual cleanup required",
                          row["id"])
        raise HTTPException(500, "お知らせの作成中にエラーが発生しました")
    return {"ok": True, "announcement": _announcement_out(row, datetime.now(timezone.utc))}


@base.extras_router.patch("/admin/announcements/{id}", tags=["運営掲示板"], response_model=board.AnnouncementMutateResponse)
def announcement_patch(id: int, req: AnnouncementPatchReq, request: Request):
    """お知らせを部分更新する（管理者のみ）。`published=false` で非公開化。監査は fail-closed: 書けなければ更新前の状態へ復元して 500 を返す。"""
    u = base._current_user(request)
    base._require_admin(u)
    before = store.get_announcement(id)
    if not before:
        raise HTTPException(404, "お知らせが見つかりません")
    title = req.title.strip() if req.title is not None else None
    if title is not None and not title:
        raise HTTPException(422, "タイトルは空にできません")
    body = req.body.strip() if req.body is not None else None
    if body is not None and not body:
        raise HTTPException(422, "本文は空にできません")
    if req.category is not None and req.category not in _ANNOUNCEMENT_CATEGORIES:
        raise HTTPException(422, "category は maintenance / case / notice のみ")
    # publish_at/expire_at は書込専用キーと同じ扱い: 未指定(None)は kwarg 自体を渡さず（store 側の `_UNSET`＝変更しない）、""は明示的に None（NULL へクリア）として渡す。
    dt_kwargs = {}
    if req.publish_at is not None:
        dt_kwargs["publish_at"] = base._parse_announcement_dt(req.publish_at, "公開日時")
    if req.expire_at is not None:
        dt_kwargs["expire_at"] = base._parse_announcement_dt(req.expire_at, "掲載終了日時")
    # publish_at/expire_at の順序検証は、`update_announcement` 内の `SELECT...FOR UPDATE` で取得したロック済みの現在値に対して行う（並行 PATCH の競合を防ぐ）。ここでは呼ばず store 層へ委譲する。
    try:
        row = store.update_announcement(id, title=title, body=body, category=req.category,
                                        pinned=req.pinned, published=req.published, **dt_kwargs)
    except store.AnnouncementOrderError as e:
        raise HTTPException(422, str(e))
    if row is None:
        raise HTTPException(404, "お知らせが見つかりません")
    try:
        store.audit(u["uid"], "announcement.updated", "announcement", f"announcement:{id}",
                    before_state={"title": before["title"], "category": before["category"],
                                  "published": before["published"],
                                  "publish_at": before["publish_at"].isoformat() if before.get("publish_at") else None,
                                  "expire_at": before["expire_at"].isoformat() if before.get("expire_at") else None},
                    after_state={"title": row["title"], "category": row["category"],
                                 "published": row["published"],
                                 "publish_at": row["publish_at"].isoformat() if row.get("publish_at") else None,
                                 "expire_at": row["expire_at"].isoformat() if row.get("expire_at") else None},
                    outcome="success", severity="info")
    except Exception:
        base._log.critical("audit write failed for announcement.updated – restoring announcement %s (fail-closed)", id)
        try:
            # updated_at まで含めて完全に before へ戻す（`update_announcement` は updated_at=now() を打つため使わない）。
            store.restore_announcement_state(id, before)
        except Exception:
            base._log.critical("compensating restore also failed for announcement %s – manual cleanup required", id)
        raise HTTPException(500, "お知らせの更新中にエラーが発生しました")
    return {"ok": True, "announcement": _announcement_out(row, datetime.now(timezone.utc))}


@base.extras_router.delete("/admin/announcements/{id}", tags=["運営掲示板"])
def announcement_delete(id: int, request: Request):
    """お知らせを削除する（管理者のみ）。監査は fail-closed: 書けなければ id/created_at/updated_at を含めて削除前の状態へ復元し、500 を返す。"""
    u = base._current_user(request)
    base._require_admin(u)
    before = store.get_announcement(id)
    if not before:
        raise HTTPException(404, "お知らせが見つかりません")
    store.delete_announcement(id)
    try:
        store.audit(u["uid"], "announcement.deleted", "announcement", f"announcement:{id}",
                    before_state={"title": before["title"], "category": before["category"],
                                  "publish_at": before["publish_at"].isoformat() if before.get("publish_at") else None,
                                  "expire_at": before["expire_at"].isoformat() if before.get("expire_at") else None},
                    outcome="success", severity="info")
    except Exception:
        base._log.critical("audit write failed for announcement.deleted – restoring announcement %s (fail-closed)", id)
        try:
            store.restore_announcement(before)
        except Exception:
            base._log.critical("compensating restore also failed for announcement %s – manual cleanup required", id)
        raise HTTPException(500, "お知らせの削除中にエラーが発生しました")
    return {"ok": True}
