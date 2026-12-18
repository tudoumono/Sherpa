"""運営掲示板の応答の型。"""
from __future__ import annotations

from pydantic import BaseModel

from . import base


# ---- 運営掲示板 ----

class AnnouncementOut(BaseModel):
    id: int
    author_uid: str
    title: str
    body: str
    category: str
    pinned: bool
    published: bool
    publish_at: base.WireDateTime | None
    expire_at: base.WireDateTime | None
    status: str
    created_at: base.WireDateTime
    updated_at: base.WireDateTime


class AnnouncementsListResponse(BaseModel):
    """お知らせ一覧（GET /announcements）。"""
    announcements: list[AnnouncementOut]


class AnnouncementMutateResponse(BaseModel):
    """お知らせの作成・更新結果（POST /admin/announcements・PATCH /admin/announcements/{id}）。"""
    ok: bool
    announcement: AnnouncementOut
