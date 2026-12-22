"""道具のサーバー（HTTP の窓口）の鍵の台帳（`mcp_keys`）。鍵そのものは DB に残さず SHA-256 のハッシュだけ持つ。
行は「ハッシュ・文脈（`McpContext` に渡す dict）・利用者・資料フォルダ・作った時刻・期限・無効にした時刻」。
文脈には道具の設定（`mcp_context.McpContext` が読む名前）だけを入れる。秘密を含む設定（`SHERPA_MCP_SETTINGS`・パスワード・トークン・鍵・資格情報入りの URL）は入れず、窓口が自分のプロセスの設定（DB・環境）から読む。
発行（`issue_key`）・無効化（`revoke_key`）・確かめ（`lookup_key`）が窓口と回答の側の接点。
設計: docs/design/codex.md「MCP の道具」
"""
from __future__ import annotations

import hashlib
import re
import secrets
import threading

from .db import _connect, _ensure

KEY_PREFIX = "smk_"

_NAME_RE = re.compile(r"^SHERPA" r"_MCP_[A-Z0-9_]+$")
_SECRET_NAME_RE = re.compile(r"(PASSWORD|TOKEN|SECRET|CREDENTIAL|API_KEY|SETTINGS)")
_URL_CREDENTIALS_RE = re.compile(r"://[^/\s@]*@")


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def new_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def validate_context(context: dict) -> dict:
    """文脈の dict を検べて返す。名前が道具の設定の形でない・秘密を含む名前・値が文字列でない・資格情報入りの URL は `ValueError`。"""
    if not isinstance(context, dict):
        raise ValueError("文脈は dict で渡してください")
    for name, value in context.items():
        if not isinstance(name, str) or not _NAME_RE.match(name) or _SECRET_NAME_RE.search(name):
            raise ValueError(f"文脈に入れられない設定名です: {name!r}")
        if not isinstance(value, str) or _URL_CREDENTIALS_RE.search(value):
            raise ValueError(f"文脈の値は文字列で、資格情報を含めないでください: {name}")
    return dict(context)


def context_from_env(env: dict) -> dict:
    """子へ渡す環境変数の dict から、文脈に入れてよい設定（`validate_context` を通るもの）だけを取り出す。
    秘密を含む名前・道具の設定の形でない名前（接続先・プロキシなど）・資格情報入りの値は入れない（窓口が自分の環境・DB から読む）。"""
    return {k: v for k, v in env.items()
            if isinstance(k, str) and _NAME_RE.match(k) and not _SECRET_NAME_RE.search(k)
            and isinstance(v, str) and not _URL_CREDENTIALS_RE.search(v)}


_pending_lock = threading.Lock()
_pending_revocations: set[str] = set()


def retry_revocations() -> None:
    """同じプロセスで終了時に失効できなかった鍵をまとめて再試行する。"""
    with _pending_lock:
        pending = sorted(_pending_revocations)
    if not pending:
        return
    _ensure(connect_timeout=2)
    with _connect(connect_timeout=2, options="-c statement_timeout=2000") as c:
        c.execute("UPDATE mcp_keys SET revoked_at = now() WHERE key_hash = ANY(%s) AND revoked_at IS NULL",
                  (pending,))
    with _pending_lock:
        _pending_revocations.difference_update(pending)


def defer_revocation(key: str) -> None:
    """再試行用にハッシュだけを保持する。"""
    with _pending_lock:
        _pending_revocations.add(hash_key(key))


def issue_key(context: dict, *, user_id: str, world: str, ttl_sec: float) -> str:
    """鍵を発行して平文の鍵を返す（戻した後は DB から復元できない）。`ttl_sec` 秒後に期限切れ。
    `SHERPA_MCP_WORLD` は `world` で上書きする（鍵の資料フォルダが文脈の資料フォルダ）。"""
    retry_revocations()
    ctx = validate_context(context)
    ctx["SHERPA_MCP_WORLD"] = world
    key = new_key()
    from psycopg.types.json import Json
    _ensure()
    with _connect() as c:
        c.execute(
            "INSERT INTO mcp_keys (key_hash, context, user_id, world, expires_at) "
            "VALUES (%s, %s, %s, %s, now() + make_interval(secs => %s))",
            (hash_key(key), Json(ctx), user_id, world, float(ttl_sec)))
    return key


def revoke_key(key: str) -> bool:
    """鍵を無効にする。まだ有効だった鍵を無効にしたときだけ True（無効済み・知らない鍵は False）。"""
    _ensure()
    with _connect() as c:
        row = c.execute(
            "UPDATE mcp_keys SET revoked_at = now() WHERE key_hash = %s AND revoked_at IS NULL RETURNING id",
            (hash_key(key),)).fetchone()
    return row is not None


def lookup_key(key: str) -> dict | None:
    """有効な鍵（無効化されておらず期限内）の行 `{id, context, user_id, world, created_at, expires_at}`。それ以外は None。"""
    _ensure()
    with _connect() as c:
        return c.execute(
            "SELECT id, context, user_id, world, created_at, expires_at FROM mcp_keys "
            "WHERE key_hash = %s AND revoked_at IS NULL AND expires_at > now()",
            (hash_key(key),)).fetchone()


def complete_closes(hashes, overflow: bool) -> tuple[set[int], int]:
    """終了要求の鍵を失効させ、無効にした番号と記録上限を超えた場合の既発行番号の上限を返す。"""
    _ensure(connect_timeout=2)
    with _connect(connect_timeout=2, options="-c statement_timeout=2000") as c:
        rows = c.execute(
            "UPDATE mcp_keys SET revoked_at = now() WHERE key_hash = ANY(%s) AND revoked_at IS NULL RETURNING id",
            (list(hashes),)).fetchall()
        cutoff = c.execute("SELECT COALESCE(max(id), 0) AS last_id FROM mcp_keys").fetchone()["last_id"] if overflow else 0
    return {row["id"] for row in rows}, cutoff


def live_key_ids(ids) -> set[int]:
    """`ids` のうち、いま有効な鍵の id（窓口が失効した鍵の状態を捨てるために引く）。"""
    ids = list(ids)
    if not ids:
        return set()
    _ensure()
    with _connect() as c:
        rows = c.execute(
            "SELECT id FROM mcp_keys WHERE id = ANY(%s) AND revoked_at IS NULL AND expires_at > now()",
            (ids,)).fetchall()
    return {r["id"] for r in rows}


def purge_stale(retain_sec: float = 86400.0) -> int:
    """期限切れ・無効化から `retain_sec` 秒を過ぎた行を消して件数を返す。"""
    _ensure()
    with _connect() as c:
        cur = c.execute(
            "DELETE FROM mcp_keys WHERE "
            "COALESCE(revoked_at, expires_at) < now() - make_interval(secs => %s)",
            (float(retain_sec),))
        return cur.rowcount
