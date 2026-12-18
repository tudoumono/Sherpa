"""会話管理・会話共有・チャットの応答の型。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from . import base


# ===== 会話管理・会話共有（sherpa/routers/conversations.py・shares.py） =====

class ForkedFromInfo(BaseModel):
    """フォーク元の出所表示（編集不可）。`name` は表示名未設定/退会等で `None` になりうる。"""
    share_id: int
    user_id: str
    name: str | None
    at: base.WireDateTime


class ConversationSearchMatch(BaseModel):
    """履歴検索（`GET /conversations?q=`）が行に付ける一致箇所。`where="title"` はタイトル一致、`"message"` は本文一致。"""
    where: Literal["title", "message"]
    snippet: str


class ConversationSummary(BaseModel):
    """会話一覧（`GET /conversations`）の1行。`match` は `q` 指定時のみ付く。response_model は付与しない（`version` が OpenAPI に露出するため）。"""
    id: int
    title: str | None
    version: str
    pinned: bool
    updated_at: base.WireDateTime
    origin: str
    read_only: bool
    received_at: base.WireDateTime | None
    shared_by_user_id: str | None
    shared_by_name: str | None
    share_status: str | None
    share_expires_at: base.WireDateTime | None = None  # 受領共有の実効期限（それ以外は None）
    forked_from: ForkedFromInfo | None = None
    match: ConversationSearchMatch | None = None


class UserSuggestItem(BaseModel):
    uid: str
    display_name: str | None


class UsersSuggestResponse(BaseModel):
    """ユーザー候補（GET /users/suggest）。"""
    users: list[UserSuggestItem]


class ShareCreateResponse(BaseModel):
    """会話共有の作成（POST /conversations/{cid}/shares）。"""
    ok: bool
    share_id: int
    url: str
    note: str


class ConversationForkResponse(BaseModel):
    """会話のフォーク（POST /conversations/{wid}/fork）。"""
    ok: bool
    conversation_id: int


class ConversationShareRefreshResponse(BaseModel):
    """会話共有の更新（POST /conversation-shares/{share_id}/refresh）。"""
    ok: bool
    share_id: int
    refreshed_at: base.WireDateTime


class ConversationShareExtendResponse(BaseModel):
    """会話共有の期限延長（POST /conversation-shares/{share_id}/extend）。"""
    ok: bool
    share_id: int
    expires_at: base.WireDateTime


class ShareInviteeItem(BaseModel):
    uid: str
    name: str | None
    accepted_at: base.WireDateTime | None


class ShareListItem(BaseModel):
    """会話共有一覧（`GET /conversations/{cid}/shares`）の1件。"""
    share_id: int
    sanitized: bool
    created_at: base.WireDateTime
    expires_at: base.WireDateTime | None
    revoked_at: base.WireDateTime | None
    refreshed_at: base.WireDateTime | None
    last_used_at: base.WireDateTime | None
    invitees: list[ShareInviteeItem]


# ===== チャット（sherpa/routers/chat.py） =====

class ChatTurnStartResponse(BaseModel):
    """チャットターンの開始（POST /chat/turns）。"""
    turn_id: str
    conversation_id: int


class ChatTurnStopResponse(BaseModel):
    """チャットターンの停止（POST /chat/turns/{turn_id}/stop）。"""
    ok: bool


class ChatTurnRunning(BaseModel):
    """`GET /chat/turns/running` の1要素。`started_at` は文字列。"""
    turn_id: str
    conversation_id: int
    started_at: str
    scope_paths: list[str] | None = None  # 送信時に選んだフォルダ（`all=true` は null）
    scope_all: bool | None = None  # 送信時の範囲が全体か（空の scope_paths は全体か未選択か、これで区別する。`all=true` は null）
    uid: str | None = None  # `all=true`（管理者）のときだけ値が入る（それ以外は null）


class ChatTurnsRunningResponse(BaseModel):
    turns: list[ChatTurnRunning]
