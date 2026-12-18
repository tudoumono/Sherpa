"""API の型が共通で使う型（日時の書き出し）。"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import PlainSerializer


# 全 datetime フィールドの型。`PlainSerializer` で `.isoformat()` を明示し、response_model の有無で `Z` 表記と `+00:00` 表記が変わらないようにする
WireDateTime = Annotated[datetime, PlainSerializer(lambda v: v.isoformat(), return_type=str)]
