"""割り当てた Infinity での再ランキング。質問と候補の本文を送り、並べ替えた候補の番号を返す。
設計: docs/proposals/2026-12-23-AI接続先とモデルの割り当て.md「4. 再ランキングの比較」

守ること: 送信の直前に割り当て・登録・用途・許可リスト・鍵を DB から読み直す。候補の権限と範囲は呼び出し元が確かめる。
失敗は閉じたコードだけで伝え、質問・本文・鍵・接続先を例外やログに載せない。
"""
from __future__ import annotations

import os
import time

from . import infinity, infinity_checks, infinity_keys, llm_hosts, store

USE = "rerank"


class Unavailable(Exception):
    """再ランキングできなかった。`reason` は閉じたコード。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _assignment(system) -> tuple[str, str] | None:
    row = (system.get("ai_assignments") or {}).get(USE) or {}
    addr, model = row.get("connection"), row.get("model")
    return (addr, model) if addr and model else None


def assigned() -> bool:
    """再ランキングのモデルが割り当て済みか（道具の一覧の表示用。送信の可否は `rank` が確かめ直す）。"""
    try:
        return _assignment(store.get_system_settings()) is not None
    except Exception:  # 設定を読めなければ出さない
        return False


def _target(timeout: float) -> tuple[infinity.Endpoint, str]:
    # 親から渡された設定の写しは古い場合があり、送信してよいかを確かめ直せない
    system = None if os.environ.get(store.CHILD_SNAPSHOT_ENV) else infinity_checks.fresh_settings(
        connect_timeout=timeout, statement_timeout_ms=int(timeout * 1000))
    if system is None:
        raise Unavailable("settings_unavailable")
    target = _assignment(system)
    if target is None:
        raise Unavailable("not_assigned")
    addr, model = target
    models = ((system.get("ai_registry") or {}).get(addr) or {}).get("models") or []
    if not any(m.get("name") == model and m.get(USE) for m in models):
        raise Unavailable("not_registered")
    try:
        infinity_checks.require_registered(system, addr)
    except llm_hosts.PreflightRejected:
        raise Unavailable("not_allowed") from None
    return infinity_keys.endpoint(system, addr), model


def rank(query: str, texts: list[str], *, timeout: float) -> list[int]:
    """関連度の高い順の `texts` の番号（全件・同点は渡した順）。できなければ `Unavailable`。`timeout` は設定の読み直しから応答までの合計。"""
    until = time.monotonic() + timeout
    endpoint, model = _target(timeout)
    remaining = until - time.monotonic()
    if remaining <= 0:
        raise Unavailable("deadline")
    try:
        ranked = infinity.rerank(endpoint, model, query, texts, allowed_urls=[endpoint.base_url], timeout=remaining)
    except llm_hosts.PreflightRejected:
        raise Unavailable("not_allowed") from None
    except infinity.InfinityError as exc:
        raise Unavailable(f"rerank_{exc.kind}") from None
    except ValueError:
        raise Unavailable("invalid_input") from None
    if time.monotonic() > until:
        raise Unavailable("deadline")
    return [r.index for r in ranked]
