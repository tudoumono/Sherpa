"""個人設定（`user_settings`）と、利用者・セッション・共有・監査の DDL。
`db._SCHEMA` へは `USER_SETTINGS_SCHEMA`・OCR の表・`AUTH_SCHEMA` の順で展開される。
設計: docs/design/data.md「PostgreSQL（主な表と役割）」
"""
from __future__ import annotations

USER_SETTINGS_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS user_settings (
        user_id TEXT PRIMARY KEY,
        agent TEXT NOT NULL DEFAULT 'codex',
        openai_api_key TEXT,
        ollama_url TEXT NOT NULL DEFAULT '',      -- ''＝未設定（中央既定に従う）
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        codex_model_provider TEXT NOT NULL DEFAULT ''  -- Codex CLI の接続先（openai / ollama）。''＝openai として扱う
    )""",
    # 画面に出ない個人設定の列（実行経路が読まないもの）は起動時に撤去する。
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS codex_reasoning",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS codex_model",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS codex_web_search",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS openai_model",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS ollama_model",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS extract_provider",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS intent_model",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS graph_provider",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS intent_provider",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS embed_provider",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS system_prompt",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS gemini_model",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS bedrock_region",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS bedrock_model",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS sub_profile",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS sub_planner",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS search_helper",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS search_helper_model",
    # 閉じた AI 提供元（Gemini・Bedrock）の旧い鍵の列。値ごと撤去する。
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS gemini_api_key",
    "ALTER TABLE user_settings DROP COLUMN IF EXISTS bedrock_api_key",
]

AUTH_SCHEMA = [
    # 認証・ユーザー管理・会話共有。users がアプリの正本で、uid（文字列キー）が conversations/user_settings.user_id と接続する。
    """CREATE TABLE IF NOT EXISTS users (
        id BIGSERIAL PRIMARY KEY,
        uid TEXT UNIQUE,
        email TEXT UNIQUE,
        display_name TEXT,
        password_hash TEXT,
        role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user','admin')),
        status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','disabled','pending')),
        must_change_password BOOLEAN NOT NULL DEFAULT false,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_login_at TIMESTAMPTZ
    )""",
    # PostgreSQL の初回起動で scripts/install/seed_admin.sql が email と role だけの users 表を先に作るので、残りの列はここで足す（消さない）。
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS uid TEXT UNIQUE",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS display_name TEXT",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash TEXT",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'active'",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS must_change_password BOOLEAN NOT NULL DEFAULT false",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_login_at TIMESTAMPTZ",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now()",
    # email は任意（uid がキー）なので nullable に緩める（冪等）。
    "ALTER TABLE users ALTER COLUMN email DROP NOT NULL",
    # seed admin を uid='admin' に接続する（既存 email があれば埋める）。
    "UPDATE users SET uid='admin' WHERE email='admin@sherpa.local' AND uid IS NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS users_uid_key ON users(uid)",
    # セッション（cookie の opaque token は hash で保存）。
    """CREATE TABLE IF NOT EXISTS auth_sessions (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL,
        token_hash TEXT UNIQUE NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at TIMESTAMPTZ NOT NULL,
        last_seen_at TIMESTAMPTZ,
        revoked_at TIMESTAMPTZ
    )""",
    "CREATE INDEX IF NOT EXISTS auth_sessions_user ON auth_sessions(user_id, expires_at)",
    # 共有リンク（token hash・期限・取消・招待）。conversations は「所有」と「受領共有」の両対応（受領はメッセージをコピーせず元会話を参照）。
    """CREATE TABLE IF NOT EXISTS conversation_shares (
        id BIGSERIAL PRIMARY KEY,
        conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        owner_user_id TEXT NOT NULL,
        token_hash TEXT UNIQUE NOT NULL,
        scope TEXT NOT NULL DEFAULT 'view' CHECK (scope IN ('view')),
        expires_at TIMESTAMPTZ,                   -- NULL = 無期限
        revoked_at TIMESTAMPTZ,
        created_by TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_used_at TIMESTAMPTZ,
        refreshed_at TIMESTAMPTZ                  -- サニタイズ共有の再共有（スナップショット更新）で最後に取り直した時刻。NULL＝一度も refresh していない
    )""",
    "CREATE INDEX IF NOT EXISTS conversation_shares_conv ON conversation_shares(conversation_id)",
    """CREATE TABLE IF NOT EXISTS conversation_share_invites (
        id BIGSERIAL PRIMARY KEY,
        share_id BIGINT NOT NULL REFERENCES conversation_shares(id) ON DELETE CASCADE,
        invitee_user_id TEXT NOT NULL,
        invited_by TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        accepted_at TIMESTAMPTZ
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS share_invites_user_unique ON conversation_share_invites(share_id, invitee_user_id)",
    # conversations と conversation_shares は相互参照のため、共有側を作った後で conversations へ足す。
    "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS share_id BIGINT REFERENCES conversation_shares(id)",
    # 同じユーザー・同じ share は履歴に 1 行だけ（受領ラッパーの冪等キー）。
    "CREATE UNIQUE INDEX IF NOT EXISTS conv_received_share_once ON conversations(user_id, share_id) "
    "WHERE origin='received_share' AND share_id IS NOT NULL AND deleted_at IS NULL",
    # 受領共有ラッパーを自分の会話として複製した出所（フォーク元）。`forked_from_share_id` は共有が後で消えても残るよう SET NULL にする。
    "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS forked_from_share_id BIGINT "
    "REFERENCES conversation_shares(id) ON DELETE SET NULL",
    # uid スラッグ形式を DB でも強制する（多層防御）。NULL uid も拒否する（CHECK は NULL を通すため IS NOT NULL を含める）。古い制約があれば先に DROP して正しい定義で再追加する（冪等）。
    """DO $$ BEGIN
      -- 旧制約（NULL uid を通す可能性あり）が存在すれば先に DROP。
      IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'users_uid_format' AND conrelid = 'users'::regclass
      ) THEN
        ALTER TABLE users DROP CONSTRAINT users_uid_format;
      END IF;
      -- 正しい定義で追加（NOT VALID = 既存行を即時スキャンしない）。
      ALTER TABLE users ADD CONSTRAINT users_uid_format
        CHECK (uid IS NOT NULL AND uid ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$') NOT VALID;
    END $$""",
    # VALIDATE（既存行が全て適合なら NOT VALID→VALID に昇格・何度呼んでも安全）。
    """DO $$ BEGIN
      IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'users_uid_format' AND conrelid = 'users'::regclass
      ) THEN
        ALTER TABLE users VALIDATE CONSTRAINT users_uid_format;
      END IF;
    END $$""",
    # 監査（login/share/revoke/denied 等）。
    """CREATE TABLE IF NOT EXISTS audit_log (
        id BIGSERIAL PRIMARY KEY,
        actor_user_id TEXT,
        action TEXT NOT NULL,
        resource_type TEXT NOT NULL,
        resource_id TEXT,
        detail JSONB,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        outcome TEXT NOT NULL DEFAULT 'success',
        reason TEXT,
        severity TEXT NOT NULL DEFAULT 'info',
        request_id TEXT,
        session_id TEXT,
        ip_hash TEXT,
        user_agent TEXT,
        before_state JSONB,
        after_state JSONB,
        prev_hash TEXT,                           -- 改ざん検知の hash-chain（entry_hash = SHA256(prev_hash || canonical_json(row)))
        entry_hash TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS audit_log_time ON audit_log(created_at DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS audit_log_actor_time ON audit_log(actor_user_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS audit_log_action_time ON audit_log(action, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS audit_log_resource_time ON audit_log(resource_type, resource_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS audit_log_outcome_time ON audit_log(outcome, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS audit_log_request ON audit_log(request_id)",
    # chain head アンカー（単一行）。末尾行の truncation/欠落を検出するための last_id/last_hash/cnt で、audit() が同一 tx で更新し、verify() が末尾行と照合する。
    """CREATE TABLE IF NOT EXISTS audit_chain_head (
        singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
        last_id BIGINT,
        last_hash TEXT,
        cnt BIGINT NOT NULL DEFAULT 0,
        chain_start_id BIGINT                     -- 最初の hashed 行 id（一度だけ set）。chain 開始後の NULL-hash 偽行注入を検出する基準
    )""",
]
