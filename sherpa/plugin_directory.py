"""チャットプラグインの配置先と全員向けの利用設定。"""
from __future__ import annotations

import os
import re
from pathlib import Path

from .safe_open import open_file_nofollow_walk

SETTING = "chat_plugin_switches"
REVISIONS = "chat_plugin_revisions"


def directory() -> Path:
    return Path(os.getenv("SHERPA_CHAT_EXTENSIONS_DIR") or Path(__file__).resolve().parents[1] / "chat-extensions")


def valid_id(key: str) -> bool:
    return bool(re.fullmatch("[a-z][a-z0-9-]{0,31}", key)) and key not in {"investigate", "author"}


def discover() -> list[str]:
    root = directory()
    if not root.is_absolute():
        raise ValueError("プラグインの配置先には絶対パスを指定してください。")
    try:
        fd = open_file_nofollow_walk(root, (".",))
    except FileNotFoundError:
        return []
    try:
        result = []
        with os.scandir(fd) as entries:
            for entry in entries:
                if not valid_id(entry.name) or not entry.is_dir(follow_symlinks=False):
                    continue
                try:
                    child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    try:
                        os.stat("manifest.json", dir_fd=child, follow_symlinks=False)
                    finally:
                        os.close(child)
                except FileNotFoundError:
                    continue
                except OSError:
                    # 読めない候補も管理画面の定義検査に渡す。
                    pass
                result.append(entry.name)
        return sorted(result)
    finally:
        os.close(fd)


def _read(key: str):
    from .store import db

    db._ensure()
    with db._connect() as conn:
        row = conn.execute("SELECT value FROM system_settings WHERE key=%s", (key,)).fetchone()
    if not row:
        return None
    if not isinstance(row["value"], dict):
        raise ValueError("プラグインの設定を確認してください。")
    return row["value"]


def revisions() -> dict | None:
    return _read(REVISIONS)


def valid_revision(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch("[a-f0-9]{64}", value))


def switches() -> dict[str, bool] | None:
    values = _read(SETTING)
    if values is None:
        return None
    if not all(valid_id(k) and type(v) is bool for k, v in values.items()):
        raise ValueError("プラグインの利用設定を確認してください。")
    return values


def enabled(values: dict[str, bool] | None) -> list[str]:
    keys = dict.fromkeys(filter(None, (s.strip() for s in os.getenv("SHERPA_CHAT_EXTENSIONS", "").split(","))), True)
    keys.update(values or {})
    return [key for key, active in keys.items() if active]
