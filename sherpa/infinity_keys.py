"""Infinity の接続先ごとの API キーの保存形と、送信に使う宛先と鍵の組。
設計: docs/proposals/2026-12-23-AI接続先とモデルの割り当て.md「1. 接続先と通信」

守ること: 鍵は登録した URL にだけ結び付け、ほかの接続先・方式へ流用しない。鍵とそのハッシュを画面・監査・依頼の写しに出さない。
"""
from __future__ import annotations

import secrets
from collections.abc import Mapping
from urllib.parse import urlparse

from pydantic import SecretStr

from . import infinity

KIND = "infinity"
SETTING = "infinity_keys"  # {URL: {"key": 鍵, "mark": 保存のたびに変わる乱数}}
_MAX_LENGTH = 4096


def configured(system) -> list[str]:
    return sorted(system.get(SETTING) or {})


def marks(system) -> dict[str, str]:
    """鍵の入れ替えを検出する印。鍵からは作らないので、比較やハッシュに使ってよい。"""
    return {addr: row["mark"] for addr, row in (system.get(SETTING) or {}).items()}


def endpoint(system, addr) -> infinity.Endpoint:
    row = (system.get(SETTING) or {}).get(addr)
    return infinity.Endpoint(addr, row["key"] if row else None)


def updates(system, connections, changes: Mapping[str, SecretStr] | None = None) -> dict:
    """保存後の接続先 `connections` に合わせた鍵の更新。登録から外れた URL の鍵は残さない。
    `changes` は URL ごとの新しい鍵（空文字は削除）。無い URL の鍵は変えない。
    """
    from fastapi import HTTPException  # 回答のワーカーもこのモジュールを読むため、設定の保存時にだけ読む

    before = system.get(SETTING) or {}
    registered = {addr for addr, conn in connections.items() if conn.get("kind") == KIND}
    rows = {addr: row for addr, row in before.items() if addr in registered}
    for addr, secret in (changes or {}).items():
        if addr not in registered:
            raise HTTPException(422, "API キーは、登録する Infinity の接続先にだけ設定できます。")
        key = secret.get_secret_value()
        if not key:
            rows.pop(addr, None)
            continue
        if urlparse(addr).scheme != "https":
            raise HTTPException(422, "API キーを使う接続先は https:// で登録してください。")
        if len(key) > _MAX_LENGTH or not infinity.is_valid_key(key):
            raise HTTPException(422, "API キーの形式を確認してください。空白・改行・全角文字は使えません。")
        rows[addr] = {"key": key, "mark": secrets.token_hex(16)}
    return {} if rows == before else {SETTING: rows or None}
