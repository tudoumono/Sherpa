"""システム状態・管理者の動作確認・導入診断で共有する読み取りと通信エラーの分類。"""
from __future__ import annotations

import json
import socket
import urllib.request


def es_get(path: str, timeout: float, *, url: str | None = None):
    """診断対象の ES から JSON を読む。呼び出し元で経路を確認済みなら同じ URL を使う。"""
    if url is None:
        from .es import base
        url = base._url()
    with urllib.request.urlopen(url + path, timeout=timeout) as response:
        return json.loads(response.read())


def ping_es(timeout: float, *, url: str | None = None) -> None:
    es_get("/_cluster/health", timeout, url=url)


def network_error(cause: object) -> str | None:
    """例外本文を参照せず、通信失敗の種類だけを返す。"""
    if isinstance(cause, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(cause, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(cause, socket.gaierror):
        return "dns"
    return None
