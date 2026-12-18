"""システム系の追加エンドポイントの共有の土台（ルーター・ロガー・ログインと管理者の判定・日時の入力の解釈）。"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException

from sherpa.deps import _current_user, _require_admin  # noqa: F401  兄弟の部品は base を通して引く


_log = logging.getLogger("sherpa")

# router に tags を持たせない（各デコレータの tags と二重になりルート表 golden が一致しなくなる）。
extras_router = APIRouter()


def _parse_announcement_dt(value: str | None, field_label: str) -> datetime | None:
    """publish_at/expire_at の入力（ISO 8601 文字列）をパースする。空/未指定は None。naive（tzinfo 無し）は UTC 扱いに統一し（`ShareCreateReq.expires_at` と同じ）、不正な形式は 422。"""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise HTTPException(422, f"{field_label}の形式が不正です（ISO 8601 で指定してください）")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt
