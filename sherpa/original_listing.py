"""原本限定の一覧で、ルートの不達と部分的な読み落としを区別する。"""
from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from . import scope_infer
from .ingest import text_kind

PARTIAL_HEADER = "X-Sherpa-Originals-Incomplete"


class RootUnavailable(FileNotFoundError):
    """原本フォルダ自体を列挙できない。"""

    def result(self) -> dict:
        return {"error": "originals_unavailable", "notice": "原本フォルダを確認できず、一覧は未確認です。"}


@dataclass
class WalkStatus:
    incomplete: bool = False
    ledger_unavailable: bool = False

    def annotate(self, result: dict) -> None:
        if self.ledger_unavailable:
            result["ledger_notice"] = "資料台帳を取得できなかったため、原本フォルダを調べました。"
        if self.incomplete:
            result["walk_incomplete"] = True
            result["walk_notice"] = "原本フォルダの一部が未確認です。一覧と件数は確認できた範囲に限ります。"


_status: ContextVar[WalkStatus | None] = ContextVar("original_listing_status", default=None)


@contextmanager
def observe():
    """一覧を取得する呼び出しの間だけ、部分的な読み落としを記録する。"""
    status = WalkStatus()
    token = _status.set(status)
    try:
        yield status
    finally:
        _status.reset(token)


def note_ledger_unavailable():
    status = _status.get()
    if status:
        status.ledger_unavailable = True


def require_root(root: Path) -> None:
    try:
        mode = root.lstat().st_mode
    except OSError:
        raise RootUnavailable from None
    if not stat.S_ISDIR(mode):
        raise RootUnavailable


def files(root, *, deadline: float | None, strict: bool = False, also=None):
    if not root:
        raise RootUnavailable
    root = Path(root)
    require_root(root)
    skipped, unreadable = {}, []
    try:
        entries = [item for item in scope_infer.safe_files(
            root, deadline=deadline, strict=strict, also=also, skipped=skipped, unreadable=unreadable,
        ) if not text_kind.is_sensitive_doc_id(item[1])]
    except OSError:
        if strict:
            raise
        raise RootUnavailable from None
    require_root(root)
    if skipped.get("unreadable_dir") and not entries:
        # 直下のファイルの属性取得に失敗した場合も unreadable に "." が入る。
        if "." in unreadable and not skipped.get("unreadable_file"):
            raise RootUnavailable
        # 走査中の消失は unreadable に残らない。
        try:
            with os.scandir(root) as it:
                next(it, None)
        except OSError:
            raise RootUnavailable from None
    status = _status.get()
    if status and (skipped.get("unreadable_dir") or skipped.get("unreadable_file")):
        status.incomplete = True
    return entries
