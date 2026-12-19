"""個人ファイルの台帳・お知らせ・全体設定・外部連携の鍵・スキーマの版の記録の DDL。`db._SCHEMA` の `AUTH_SCHEMA` の直後へ展開される。
設計: docs/design/data.md「PostgreSQL（主な表と役割）」
"""
from __future__ import annotations

SITE_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS public.search_publications (
        world TEXT PRIMARY KEY,
        state JSONB NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS public.search_publication_files (
        world TEXT NOT NULL REFERENCES public.search_publications(world) ON DELETE CASCADE,
        slot TEXT NOT NULL CHECK (slot IN ('A','B')),
        generation UUID NOT NULL,
        files JSONB NOT NULL,
        PRIMARY KEY (world,slot)
    )""",
    # 個人 workspace 台帳。grep 専用で、ES/Neo4j の共有インデックス取り込み対象に含めない（ES の部品 `sherpa/es/` や world_graph.py はこのテーブルを参照しない）。
    """CREATE TABLE IF NOT EXISTS personal_workspace_files (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL REFERENCES users(uid) ON DELETE CASCADE,
        rel_path TEXT NOT NULL,
        original_path TEXT NOT NULL,
        size_bytes BIGINT,
        sha256 TEXT,
        status TEXT NOT NULL DEFAULT 'uploaded'
            CHECK (status IN ('uploaded','deleted','expired')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at TIMESTAMPTZ,
        deleted_at TIMESTAMPTZ,
        UNIQUE (user_id, rel_path)
    )""",
    "ALTER TABLE personal_workspace_files ADD COLUMN IF NOT EXISTS origin TEXT CHECK (origin IN ('upload','ai'))",
    "CREATE INDEX IF NOT EXISTS pwf_user ON personal_workspace_files(user_id, status)",
    # 運営掲示板（トップ画面のお知らせ）。
    """CREATE TABLE IF NOT EXISTS announcements (
        id SERIAL PRIMARY KEY,
        author_uid TEXT NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        category TEXT NOT NULL DEFAULT 'notice' CHECK (category IN ('maintenance','case','notice')),
        pinned BOOLEAN NOT NULL DEFAULT false,
        published BOOLEAN NOT NULL DEFAULT true,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        publish_at TIMESTAMPTZ,                   -- NULL は即時公開
        expire_at TIMESTAMPTZ,                    -- NULL は無期限掲載
        CONSTRAINT announcements_publish_before_expire
            CHECK (publish_at IS NULL OR expire_at IS NULL OR publish_at <= expire_at)
    )""",
    "CREATE INDEX IF NOT EXISTS announcements_pub_order ON announcements(published, pinned DESC, created_at DESC)",
    # 全体設定（system_settings・admin 書込のみ・監査つき）。全ユーザーに効く汎用 KV（value=JSONB）。優先順は system_settings > env > コード既定。
    """CREATE TABLE IF NOT EXISTS system_settings (
        key TEXT PRIMARY KEY,
        value JSONB,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_by TEXT
    )""",
    # 外部連携 API キー。ハッシュのみ保存（プレーンキーは発行レスポンスで 1 度だけ返す）。失効は soft（revoked_at）で行削除はしない。
    """CREATE TABLE IF NOT EXISTS api_keys (
        id BIGSERIAL PRIMARY KEY,
        key_hash TEXT NOT NULL UNIQUE,
        key_prefix TEXT NOT NULL,
        label TEXT NOT NULL,
        created_by TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        revoked_at TIMESTAMPTZ,
        revoked_by TEXT,
        last_used_at TIMESTAMPTZ,
        allowed_worlds TEXT[],                    -- キーの world スコープ。NULL=全 world 許可・空配列=どの world も許可しない
        expires_at TIMESTAMPTZ,                   -- NULL=無期限
        daily_quota INTEGER,                      -- NULL=無制限
        owner_uid TEXT,                           -- 自己発行キーの uid・NULL=admin 発行
        client_op_id TEXT,                        -- 発行 UI が生成する相関トークン（秘密ではない・UUID）。POST 応答が失われたとき、回復エンドポイント（`ext_key_recover`/`ext_self_key_recover`・`revoke_unconfirmed_key_by_client_op_id`）がこの値を認証主体・所有条件と同一 SQL で照合して失効する
        webhook_url TEXT,                         -- キー 1 本につき Webhook 宛先 1 本（NULL=無効）
        webhook_secret TEXT,                      -- HMAC-SHA256 の署名生成に平文が要るため平文保管し、応答/一覧には出さない（発行応答でのみ 1 度返す・`system_extras.py::_key_created_out`）
        CONSTRAINT api_keys_daily_quota_range
            CHECK (daily_quota IS NULL OR (daily_quota > 0 AND daily_quota <= 1000000))
    )""",
    "ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS permissions TEXT[]",
    "ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS revision BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS rotation_id TEXT",
    "CREATE INDEX IF NOT EXISTS api_keys_active ON api_keys(revoked_at) WHERE revoked_at IS NULL",
    # `client_op_id` は非NULLに限り一意（衝突は二重発行として 409 に変換する・`api_keys.insert_api_key` が制約名で判定する）。大小文字違いは同一 UUID として `lower()` の関数インデックスで一意性を強制する。
    "CREATE UNIQUE INDEX IF NOT EXISTS api_keys_client_op_id_unique "
    "ON api_keys(lower(client_op_id)) WHERE client_op_id IS NOT NULL",
    # schema バージョンの記録専用スタンプ。DDL 適用の可否判断には使わない（DDL は毎起動・全文冪等実行）。読み手は運用者のみ。
    """CREATE TABLE IF NOT EXISTS schema_version (
        id BIGSERIAL PRIMARY KEY,
        schema_hash TEXT NOT NULL,
        applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
]
