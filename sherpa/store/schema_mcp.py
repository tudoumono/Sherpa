"""道具のサーバー（HTTP の窓口）の鍵の表 `mcp_keys` の DDL。`db._SCHEMA` の `INGEST_SCHEMA` の直後へ展開される。
設計: docs/design/data.md「PostgreSQL（主な表と役割）」
"""
from __future__ import annotations

MCP_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS mcp_keys (
        id BIGSERIAL PRIMARY KEY,
        key_hash TEXT NOT NULL UNIQUE,
        context JSONB NOT NULL,
        user_id TEXT NOT NULL,
        world TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at TIMESTAMPTZ NOT NULL,
        revoked_at TIMESTAMPTZ
    )""",
]
