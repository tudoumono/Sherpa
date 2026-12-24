"""登録済みの Infinity への埋め込みの送信。再送・計量・失敗の分類は `embed_request` に任せる。
設計: docs/proposals/2026-12-23-AI接続先とモデルの割り当て.md「3. 埋め込みと公開の切り替え」

守ること: 送信のたびに登録・用途・許可リスト・鍵を DB から読み直し、確かめられなければ送らない。鍵・送った文・応答の本文を例外とログに出さない。
"""
from __future__ import annotations

import io
import time
import urllib.error

from . import embed_request, embedding_choice, infinity, infinity_checks, infinity_keys, llm_hosts, metering

PROVIDER = infinity_keys.KIND


def assignment(system: dict) -> dict | None:
    """次回の検索データ作成に割り当てた `{connection, model}`。埋め込みを使わない設定・未割り当ては None。"""
    return None if infinity_checks.disabled("embed") else (system.get("ai_assignments") or {}).get("embed")


def require_allowed(system: dict, url: str, model: str) -> None:
    """接続先とモデルが埋め込みの用途で登録され、許可リストにもあることを確かめる。違えば `PreflightRejected`。"""
    infinity_checks.require_registered(system, url)
    if not infinity_checks._registered(system, "embed", url, model):
        raise llm_hosts.PreflightRejected("埋め込み用に登録された Infinity のモデルではありません")


def dimension(url: str, model: str, *, timeout_s: int) -> int | None:
    """1 件を実際に埋め込んで次元を測る。測れなければ None。"""
    if embedding_choice.deferred():
        return None
    vectors, _failure = embed_request.reach_with_failure(
        ["dimension probe"], {"provider": PROVIDER, "url": url, "model": model, "dim": None, "timeout_s": timeout_s},
        deadline_s=timeout_s)
    return len(vectors[0]) if vectors else None


def send(texts: list, c: dict, timeout: float) -> list:
    """1 回分の送信（再送なし）。`timeout` は設定の読み直しと送信の合計。"""
    until = time.monotonic() + timeout
    url, model = c["url"], c["model"]
    if infinity_checks.disabled("embed"):
        raise llm_hosts.PreflightRejected("埋め込みを使わない設定です")
    system = infinity_checks.fresh_settings(connect_timeout=timeout, statement_timeout_ms=int(timeout * 1000))
    if system is None:
        raise llm_hosts.PreflightRejected("設定を読めないため送信しません")
    require_allowed(system, url, model)
    endpoint = infinity_keys.endpoint(system, url)
    remaining = until - time.monotonic()
    if remaining <= 0:
        embed_request._note_failure(embed_request.EmbedFailure("deadline"))
        raise llm_hosts.PreflightRejected("設定の読み直しで期限を過ぎたため送信しません")
    embed_request.check_send()  # 設定の読み直しを待つ間の停止要求で、本文を送らない
    try:
        vectors = infinity.embed(endpoint, model, texts, allowed_urls=[url], dimension=c.get("dim"), timeout=remaining)
    except infinity.InfinityError as exc:
        raise _send_error(exc) from None
    metering.acc_add(None)  # 応答の使用量は通信部品が返さないので、トークンは不明として数える
    return vectors


def _send_error(exc: infinity.InfinityError) -> Exception:
    """`embed_request` が再送と件数の縮小を判断できる例外にする。応答の検証の失敗は再送しない。"""
    if exc.kind in ("http", "redirect"):
        return urllib.error.HTTPError("", exc.status, "", None, io.BytesIO())
    if exc.kind == "timeout":
        return TimeoutError()
    if exc.kind == "transport":
        return ConnectionError()
    embed_request._log.warning("infinity embedding response rejected: kind=%s", exc.kind)
    embed_request._note_failure(embed_request.EmbedFailure("dimension" if exc.kind == "dimension" else "invalid"))
    return exc
