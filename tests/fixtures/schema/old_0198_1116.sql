-- 0.19.8 系の 11/16 の版の起動時の DB の定義（init_schema の _SCHEMA）をそのまま並べたもの。表の定義だけで、データは入れない。

CREATE TABLE IF NOT EXISTS conversations (
        id SERIAL PRIMARY KEY,
        user_id TEXT NOT NULL DEFAULT 'admin',
        version TEXT NOT NULL DEFAULT 'v1',
        title TEXT,
        codex_session_id TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        pinned BOOLEAN NOT NULL DEFAULT false,
        origin TEXT NOT NULL DEFAULT 'own',
        source_conversation_id INTEGER REFERENCES conversations(id) ON DELETE SET NULL,
        shared_by_user_id TEXT,
        received_at TIMESTAMPTZ,
        read_only BOOLEAN NOT NULL DEFAULT false,
        deleted_at TIMESTAMPTZ,
        contains_personal_workspace BOOLEAN NOT NULL DEFAULT false,
        forked_from_user_id TEXT,
        forked_at TIMESTAMPTZ
    );

CREATE TABLE IF NOT EXISTS messages (
        id SERIAL PRIMARY KEY,
        conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        role TEXT NOT NULL,
        content TEXT NOT NULL DEFAULT '',
        lens TEXT,
        route JSONB,
        trace JSONB,
        answer JSONB,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        personal BOOLEAN NOT NULL DEFAULT false       -- そのターンが個人ファイル/Codex書込を使ったか（sanitized share 用）
    );

CREATE INDEX IF NOT EXISTS msg_conv ON messages(conversation_id);

CREATE TABLE IF NOT EXISTS documents (
        id SERIAL PRIMARY KEY,
        kb_id TEXT NOT NULL DEFAULT 'global',
        version TEXT NOT NULL,
        name TEXT NOT NULL,                       -- doc_id（MD=stem／ソース=basename・grep/グラフと一致）
        layer TEXT NOT NULL DEFAULT 'version',    -- common / version / personal
        scope_path TEXT,                          -- 版内のフォルダパス（版プレフィックス無し・NULL=版直下/共通）
        doctype TEXT,
        branch TEXT,                              -- source / office
        original_path TEXT,                       -- 原本（DL保証）URI
        md_path TEXT,                             -- MD化版（Office枝のみ）
        status TEXT,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        importance TEXT,                          -- `GET /documents` の台帳高速経路が実走査せず返せるよう ingest 時（`ingest/worker.py::_ledger_rows`）に 1 回だけ解決して持つ（無ければ 3 列とも NULL）
        importance_reason TEXT,
        importance_source TEXT,
        UNIQUE (kb_id, version, name)
    );

CREATE INDEX IF NOT EXISTS doc_ver ON documents(kb_id, version);

CREATE TABLE IF NOT EXISTS worlds (
        kb_id TEXT NOT NULL DEFAULT 'global',
        world_id TEXT NOT NULL,                    -- 取込ディレクトリ識別子（例 4期システム / XXX開発）
        root_path TEXT NOT NULL,                   -- 参照元のルート（WSL パス・external_reference の鏡元）
        label TEXT,                                -- 表示名
        storage_mode TEXT NOT NULL DEFAULT 'external_reference'
            CHECK (storage_mode IN ('external_reference','managed_copy')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_sig TEXT,                             -- 変更検知用の署名（フォルダ内容のハッシュ）
        last_synced_at TIMESTAMPTZ,                -- 最終同期時刻
        last_manifest JSONB,                       -- 最後に取り込んだ時点のファイル明細（rel→[mtime_ns,ctime_ns,size]）・差分チェックの基準
        last_doc_count INTEGER,                    -- 成功確定した取り込みが最後に数えた doctype 対応原本の件数（`worker._run_locked` の成功パスのみ更新・`/ext/v1/capabilities` が走査せず返す）。NULL＝未確定
        last_scan_report JSONB,                    -- 取り込み集計（`corpus_docs.scan_report()`）のキャッシュ（`GET /worlds/{wid}/status` がフォルダを歩かない）。直近の run が失敗でも直前に成功した集計を保つ。NULL＝未集計
        last_scan_report_at TIMESTAMPTZ,
        resolve_applied_sig TEXT,                  -- 最後に確定したグラフが使った解決範囲の設定のハッシュ（`resolve_settings.signature_material`・NULL/空＝設定なしで作った）。現在の設定と違えば「設定が未反映」
        resolve_settings JSONB,                    -- 解決範囲の設定（`{copy_paths:[prefix…], path_aliases:{別名:prefix}}`・`ingest/resolve_settings.py`）。NULL＝設定なし
        PRIMARY KEY (kb_id, world_id)
    );

ALTER TABLE worlds ADD COLUMN IF NOT EXISTS resolve_settings JSONB;

ALTER TABLE worlds ADD COLUMN IF NOT EXISTS resolve_applied_sig TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS worlds_root ON worlds(kb_id, root_path);

CREATE TABLE IF NOT EXISTS ingest_runs (
        id SERIAL PRIMARY KEY,
        kb_id TEXT NOT NULL DEFAULT 'global',
        version TEXT,                              -- 単一版（共通 run は NULL）
        layer TEXT NOT NULL DEFAULT 'version',     -- version / common
        source_doc_ids JSONB,                     -- 対象 documents.name[]
        status TEXT NOT NULL DEFAULT 'extracting'  -- queued/extracting/auto_published/auto_published_with_flags/failed
            CHECK (status IN ('queued','extracting','auto_published','auto_published_with_flags','failed')),
        extraction_snapshot JSONB,                -- 抽出スナップショット（件数・検証フラグ）
        published_snapshot JSONB,                 -- Neo4j 反映内容（差分・再反映の基準）
        created_by TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        published_at TIMESTAMPTZ,
        progress JSONB                            -- 実行中 run の逐次進捗（段＋done/total/更新時刻）。`status` が queued/extracting の間だけ意味を持ち、完了時（`finish_ingest_run`）に NULL へ戻す
    );

ALTER TABLE ingest_runs DROP COLUMN IF EXISTS ingest_source_id;

ALTER TABLE ingest_runs DROP COLUMN IF EXISTS scan_root;

ALTER TABLE ingest_runs DROP COLUMN IF EXISTS scope_mapping_overrides;

ALTER TABLE ingest_runs DROP COLUMN IF EXISTS republished_at;

ALTER TABLE ingest_runs ADD COLUMN IF NOT EXISTS op TEXT;

ALTER TABLE ingest_runs ADD COLUMN IF NOT EXISTS payload JSONB;

ALTER TABLE ingest_runs ADD COLUMN IF NOT EXISTS fingerprint TEXT;

ALTER TABLE ingest_runs ADD COLUMN IF NOT EXISTS app_version TEXT;

ALTER TABLE ingest_runs ADD COLUMN IF NOT EXISTS arb_keys TEXT[];

ALTER TABLE ingest_runs ADD COLUMN IF NOT EXISTS claimed_by TEXT;

DO $$ BEGIN
      IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'ingest_runs_status_check' AND conrelid = 'ingest_runs'::regclass
          AND pg_get_constraintdef(oid) NOT LIKE '%queued%'
      ) THEN
        ALTER TABLE ingest_runs DROP CONSTRAINT ingest_runs_status_check;
        ALTER TABLE ingest_runs ADD CONSTRAINT ingest_runs_status_check
          CHECK (status IN ('queued','extracting','auto_published','auto_published_with_flags','failed'));
      END IF;
    END $$;

CREATE INDEX IF NOT EXISTS run_queued ON ingest_runs(kb_id, id) WHERE status = 'queued';

CREATE TABLE IF NOT EXISTS ingest_workers (
        worker_id TEXT PRIMARY KEY,
        role TEXT NOT NULL CHECK (role IN ('web','ingest')),
        app_version TEXT,
        state TEXT NOT NULL DEFAULT 'idle' CHECK (state IN ('idle','running','waiting_version','stopping')),
        run_id INTEGER,
        current_file TEXT,
        pid INTEGER,
        started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        beat_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );

CREATE INDEX IF NOT EXISTS run_ver ON ingest_runs(kb_id, version);

CREATE INDEX IF NOT EXISTS run_ver_id ON ingest_runs(kb_id, version, id DESC);

CREATE INDEX IF NOT EXISTS run_ver_published ON ingest_runs(kb_id, version, id DESC) WHERE published_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS run_ver_published_es ON ingest_runs(kb_id, version, id DESC) WHERE published_at IS NOT NULL AND extraction_snapshot ? 'es';

DO $$ BEGIN
      IF to_regclass('ingest_sources') IS NOT NULL THEN
        IF NOT EXISTS (SELECT 1 FROM ingest_sources) THEN
          DROP TABLE ingest_sources;
        END IF;
      END IF;
    END $$;

CREATE TABLE IF NOT EXISTS name_ledger (
        world TEXT NOT NULL,
        name TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL,
        rel_path TEXT NOT NULL
    );

CREATE TABLE IF NOT EXISTS name_ledger_built (
        world TEXT PRIMARY KEY,
        built_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );

CREATE SEQUENCE IF NOT EXISTS ingest_no_seq;

ALTER TABLE worlds ADD COLUMN IF NOT EXISTS shown_ingest_no BIGINT NOT NULL DEFAULT 0;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS ingest_no BIGINT NOT NULL DEFAULT 0;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS doc_ingest_no BIGINT NOT NULL DEFAULT 0;

ALTER TABLE name_ledger ADD COLUMN IF NOT EXISTS ingest_no BIGINT NOT NULL DEFAULT 0;

ALTER TABLE name_ledger_built ADD COLUMN IF NOT EXISTS ingest_no BIGINT NOT NULL DEFAULT 0;

CREATE UNIQUE INDEX IF NOT EXISTS doc_ver_no_name ON documents(kb_id, version, ingest_no, name);

CREATE INDEX IF NOT EXISTS doc_ver_no_name_prefix ON documents(kb_id, version, ingest_no, name text_pattern_ops);

ALTER TABLE documents DROP CONSTRAINT IF EXISTS documents_kb_id_version_name_key;

CREATE INDEX IF NOT EXISTS name_ledger_world_no_name ON name_ledger(world, ingest_no, name);

DROP INDEX IF EXISTS name_ledger_world_name;

DO $$ BEGIN
      IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'name_ledger_built_pkey' AND conrelid = 'name_ledger_built'::regclass AND cardinality(conkey) = 1
      ) THEN
        ALTER TABLE name_ledger_built DROP CONSTRAINT name_ledger_built_pkey;
        ALTER TABLE name_ledger_built ADD PRIMARY KEY (world, ingest_no);
      END IF;
    END $$;

CREATE TABLE IF NOT EXISTS ingest_replacements (
        id SERIAL PRIMARY KEY,
        kb_id TEXT NOT NULL DEFAULT 'global',
        world TEXT NOT NULL,
        doc TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL CHECK (kind IN ('build','delete','cleanup')),
        ingest_no BIGINT NOT NULL,
        lock_ns INTEGER,
        lock_id INTEGER,
        source_state TEXT NOT NULL DEFAULT 'collecting'
            CHECK (source_state IN ('collecting','fixed','not_used')),
        source_sig TEXT,
        source_list JSONB,
        settings JSONB NOT NULL DEFAULT '{}',
        items JSONB NOT NULL DEFAULT '{}',
        old_things JSONB NOT NULL DEFAULT '{}',
        rebuild_reason TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (kb_id, world, doc)
    );

CREATE TABLE IF NOT EXISTS user_settings (
        user_id TEXT PRIMARY KEY,
        agent TEXT NOT NULL DEFAULT 'codex',
        openai_api_key TEXT,
        ollama_url TEXT NOT NULL DEFAULT '',      -- ''＝未設定（中央既定に従う）
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        codex_model_provider TEXT NOT NULL DEFAULT ''  -- Codex CLI の接続先（openai / ollama）。''＝openai として扱う
    );

ALTER TABLE user_settings DROP COLUMN IF EXISTS codex_reasoning;

ALTER TABLE user_settings DROP COLUMN IF EXISTS codex_model;

ALTER TABLE user_settings DROP COLUMN IF EXISTS codex_web_search;

ALTER TABLE user_settings DROP COLUMN IF EXISTS openai_model;

ALTER TABLE user_settings DROP COLUMN IF EXISTS ollama_model;

ALTER TABLE user_settings DROP COLUMN IF EXISTS extract_provider;

ALTER TABLE user_settings DROP COLUMN IF EXISTS intent_model;

ALTER TABLE user_settings DROP COLUMN IF EXISTS graph_provider;

ALTER TABLE user_settings DROP COLUMN IF EXISTS intent_provider;

ALTER TABLE user_settings DROP COLUMN IF EXISTS embed_provider;

ALTER TABLE user_settings DROP COLUMN IF EXISTS system_prompt;

ALTER TABLE user_settings DROP COLUMN IF EXISTS gemini_model;

ALTER TABLE user_settings DROP COLUMN IF EXISTS bedrock_region;

ALTER TABLE user_settings DROP COLUMN IF EXISTS bedrock_model;

ALTER TABLE user_settings DROP COLUMN IF EXISTS sub_profile;

ALTER TABLE user_settings DROP COLUMN IF EXISTS sub_planner;

ALTER TABLE user_settings DROP COLUMN IF EXISTS search_helper;

ALTER TABLE user_settings DROP COLUMN IF EXISTS search_helper_model;

ALTER TABLE user_settings DROP COLUMN IF EXISTS gemini_api_key;

ALTER TABLE user_settings DROP COLUMN IF EXISTS bedrock_api_key;

CREATE TABLE IF NOT EXISTS ocr_jobs (
        id BIGSERIAL PRIMARY KEY,
        world TEXT NOT NULL,
        source_rel_path TEXT NOT NULL,
        canonical_generation_id TEXT NOT NULL,
        source_content_hash TEXT NOT NULL,
        route_manifest_hash TEXT NOT NULL,
        route_input_id TEXT NOT NULL,
        route_input JSONB NOT NULL,
        engine_profile_hash TEXT NOT NULL,
        priority INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'queued'
            CHECK (status IN ('queued','leased','succeeded','failed','stale','cancelled')),
        attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
        max_attempts INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
        available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        lease_owner TEXT,
        lease_token TEXT,
        lease_expires_at TIMESTAMPTZ,
        result_observation_set_hash TEXT,
        result_payload JSONB,
        cache_hit BOOLEAN NOT NULL DEFAULT false,
        observation_count INTEGER CHECK (observation_count IS NULL OR observation_count >= 0),
        artifact_published BOOLEAN NOT NULL DEFAULT false,
        error_code TEXT,
        error_detail TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        finished_at TIMESTAMPTZ
    );

ALTER TABLE ocr_jobs ADD COLUMN IF NOT EXISTS cache_input_fingerprint TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS ocr_jobs_dispatch_key ON ocr_jobs(world, canonical_generation_id, source_rel_path, route_input_id, engine_profile_hash);

DO $$ DECLARE legacy record; BEGIN
      FOR legacy IN
        SELECT con.conname FROM pg_constraint con
        WHERE con.conrelid = 'ocr_jobs'::regclass AND con.contype = 'u'
          AND (SELECT array_agg(att.attname::text ORDER BY att.attname)
               FROM unnest(con.conkey) AS key(attnum)
               JOIN pg_attribute att ON att.attrelid = con.conrelid AND att.attnum = key.attnum)
              = ARRAY['canonical_generation_id','engine_profile_hash','route_input_id','world']
      LOOP
        EXECUTE format('ALTER TABLE ocr_jobs DROP CONSTRAINT %I', legacy.conname);
      END LOOP;
    END $$;

CREATE INDEX IF NOT EXISTS ocr_jobs_leaseable ON ocr_jobs(priority DESC, available_at, id) WHERE status IN ('queued','leased');

CREATE INDEX IF NOT EXISTS ocr_jobs_world_generation ON ocr_jobs(world, canonical_generation_id, status);

CREATE INDEX IF NOT EXISTS ocr_jobs_active_profile ON ocr_jobs(engine_profile_hash) WHERE status IN ('queued','leased');

CREATE INDEX IF NOT EXISTS ocr_jobs_publish_order ON ocr_jobs(world, canonical_generation_id, source_rel_path, result_observation_set_hash, id) WHERE status='succeeded' AND result_payload IS NOT NULL AND result_observation_set_hash IS NOT NULL;

CREATE TABLE IF NOT EXISTS ocr_refresh_runs (
        id BIGSERIAL PRIMARY KEY,
        world TEXT NOT NULL,
        canonical_generation_id TEXT NOT NULL,
        engine_profile_hash TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued'
            CHECK (status IN ('queued','leased','completed','failed','cancelled')),
        attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
        max_attempts INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
        cursor_rel_path TEXT,
        manifests_processed BIGINT NOT NULL DEFAULT 0 CHECK (manifests_processed >= 0),
        selected_count BIGINT NOT NULL DEFAULT 0 CHECK (selected_count >= 0),
        excluded_count BIGINT NOT NULL DEFAULT 0 CHECK (excluded_count >= 0),
        failed_binding_count BIGINT NOT NULL DEFAULT 0 CHECK (failed_binding_count >= 0),
        jobs_enqueued BIGINT NOT NULL DEFAULT 0 CHECK (jobs_enqueued >= 0),
        lease_owner TEXT,
        lease_token TEXT,
        lease_expires_at TIMESTAMPTZ,
        error_code TEXT,
        error_detail TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        finished_at TIMESTAMPTZ,
        UNIQUE (world, canonical_generation_id, engine_profile_hash)
    );

CREATE INDEX IF NOT EXISTS ocr_refresh_runs_leaseable ON ocr_refresh_runs(updated_at, id) WHERE status IN ('queued','leased');

CREATE INDEX IF NOT EXISTS ocr_refresh_runs_world_generation ON ocr_refresh_runs(world, canonical_generation_id, status);

CREATE INDEX IF NOT EXISTS ocr_refresh_runs_active_profile ON ocr_refresh_runs(engine_profile_hash) WHERE status IN ('queued','leased');

CREATE TABLE IF NOT EXISTS ocr_result_cache (
        world TEXT NOT NULL,
        input_fingerprint TEXT NOT NULL,
        engine_profile_hash TEXT NOT NULL,
        result_hash TEXT NOT NULL,
        result_payload JSONB NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_used_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (world, input_fingerprint, engine_profile_hash)
    );

CREATE TABLE IF NOT EXISTS ocr_worker_heartbeats (
        worker_id TEXT PRIMARY KEY,
        engine_profile_hash TEXT NOT NULL,
        available BOOLEAN NOT NULL,
        unavailable_reason TEXT,
        model_hashes_valid BOOLEAN NOT NULL,
        status TEXT NOT NULL DEFAULT 'starting'
            CHECK (status IN ('starting','idle','processing','unavailable','stopping')),
        metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
        started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );

CREATE INDEX IF NOT EXISTS ocr_worker_heartbeats_profile_seen ON ocr_worker_heartbeats(engine_profile_hash, last_seen_at DESC);

CREATE TABLE IF NOT EXISTS users (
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
    );

ALTER TABLE users ADD COLUMN IF NOT EXISTS uid TEXT UNIQUE;

ALTER TABLE users ADD COLUMN IF NOT EXISTS display_name TEXT;

ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash TEXT;

ALTER TABLE users ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'active';

ALTER TABLE users ADD COLUMN IF NOT EXISTS must_change_password BOOLEAN NOT NULL DEFAULT false;

ALTER TABLE users ADD COLUMN IF NOT EXISTS last_login_at TIMESTAMPTZ;

ALTER TABLE users ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now();

ALTER TABLE users ALTER COLUMN email DROP NOT NULL;

UPDATE users SET uid='admin' WHERE email='admin@sherpa.local' AND uid IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS users_uid_key ON users(uid);

CREATE TABLE IF NOT EXISTS auth_sessions (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL,
        token_hash TEXT UNIQUE NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at TIMESTAMPTZ NOT NULL,
        last_seen_at TIMESTAMPTZ,
        revoked_at TIMESTAMPTZ
    );

CREATE INDEX IF NOT EXISTS auth_sessions_user ON auth_sessions(user_id, expires_at);

CREATE TABLE IF NOT EXISTS conversation_shares (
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
    );

CREATE INDEX IF NOT EXISTS conversation_shares_conv ON conversation_shares(conversation_id);

CREATE TABLE IF NOT EXISTS conversation_share_invites (
        id BIGSERIAL PRIMARY KEY,
        share_id BIGINT NOT NULL REFERENCES conversation_shares(id) ON DELETE CASCADE,
        invitee_user_id TEXT NOT NULL,
        invited_by TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        accepted_at TIMESTAMPTZ
    );

CREATE UNIQUE INDEX IF NOT EXISTS share_invites_user_unique ON conversation_share_invites(share_id, invitee_user_id);

ALTER TABLE conversations ADD COLUMN IF NOT EXISTS share_id BIGINT REFERENCES conversation_shares(id);

CREATE UNIQUE INDEX IF NOT EXISTS conv_received_share_once ON conversations(user_id, share_id) WHERE origin='received_share' AND share_id IS NOT NULL AND deleted_at IS NULL;

ALTER TABLE conversations ADD COLUMN IF NOT EXISTS forked_from_share_id BIGINT REFERENCES conversation_shares(id) ON DELETE SET NULL;

DO $$ BEGIN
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
    END $$;

DO $$ BEGIN
      IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'users_uid_format' AND conrelid = 'users'::regclass
      ) THEN
        ALTER TABLE users VALIDATE CONSTRAINT users_uid_format;
      END IF;
    END $$;

CREATE TABLE IF NOT EXISTS audit_log (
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
    );

CREATE INDEX IF NOT EXISTS audit_log_time ON audit_log(created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS audit_log_actor_time ON audit_log(actor_user_id, created_at DESC);

CREATE INDEX IF NOT EXISTS audit_log_action_time ON audit_log(action, created_at DESC);

CREATE INDEX IF NOT EXISTS audit_log_resource_time ON audit_log(resource_type, resource_id, created_at DESC);

CREATE INDEX IF NOT EXISTS audit_log_outcome_time ON audit_log(outcome, created_at DESC);

CREATE INDEX IF NOT EXISTS audit_log_request ON audit_log(request_id);

CREATE TABLE IF NOT EXISTS audit_chain_head (
        singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
        last_id BIGINT,
        last_hash TEXT,
        cnt BIGINT NOT NULL DEFAULT 0,
        chain_start_id BIGINT                     -- 最初の hashed 行 id（一度だけ set）。chain 開始後の NULL-hash 偽行注入を検出する基準
    );

CREATE TABLE IF NOT EXISTS personal_workspace_files (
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
    );

CREATE INDEX IF NOT EXISTS pwf_user ON personal_workspace_files(user_id, status);

CREATE TABLE IF NOT EXISTS announcements (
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
    );

CREATE INDEX IF NOT EXISTS announcements_pub_order ON announcements(published, pinned DESC, created_at DESC);

CREATE TABLE IF NOT EXISTS system_settings (
        key TEXT PRIMARY KEY,
        value JSONB,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_by TEXT
    );

CREATE TABLE IF NOT EXISTS api_keys (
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
    );

CREATE INDEX IF NOT EXISTS api_keys_active ON api_keys(revoked_at) WHERE revoked_at IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS api_keys_client_op_id_unique ON api_keys(lower(client_op_id)) WHERE client_op_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS schema_version (
        id BIGSERIAL PRIMARY KEY,
        schema_hash TEXT NOT NULL,
        applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );

CREATE TABLE IF NOT EXISTS usage_events (
        id BIGSERIAL PRIMARY KEY,
        ts TIMESTAMPTZ NOT NULL DEFAULT now(),
        kind TEXT NOT NULL,
        provider TEXT NOT NULL,
        model TEXT,
        input_tokens BIGINT,
        cached_input_tokens BIGINT,
        output_tokens BIGINT,
        reasoning_output_tokens BIGINT,
        calls INTEGER NOT NULL DEFAULT 1,
        user_id TEXT,
        world TEXT,
        elapsed_ms BIGINT,                        -- LLM 呼び出しの所要時間。NULL＝計測スコープ（`metering.acc_begin`/`acc_end`）の外で記録された行
        conversation_id BIGINT,                   -- 会話ごとの補助 AI 使用量の集計キー。NULL＝会話 id が未確定の経路
        meta JSONB                                -- 表示・分析用の付帯内訳（kind='chat-round'＝査読の巡別記録: 巡番号・evaluator の判定と不足の軸・引用件数の増分・巡内の limits 増分・主張の区分内訳・役割別のトークン）。課金集計（`store/usage.py`）は読まない。NULL＝付帯内訳を持たない行
    );

CREATE INDEX IF NOT EXISTS idx_usage_events_ts ON usage_events (ts);

CREATE INDEX IF NOT EXISTS idx_usage_events_conversation_id ON usage_events (conversation_id);

CREATE TABLE IF NOT EXISTS message_feedback (
        id SERIAL PRIMARY KEY,
        message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
        user_id TEXT NOT NULL,
        rating TEXT NOT NULL CHECK (rating IN ('up','down')),
        tags TEXT[] NOT NULL DEFAULT '{}',
        comment TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (message_id, user_id)
    );

CREATE TABLE IF NOT EXISTS depth_quality_runs (
        id BIGSERIAL PRIMARY KEY,
        ts TIMESTAMPTZ NOT NULL DEFAULT now(),
        rounds INTEGER NOT NULL,
        correct INTEGER NOT NULL DEFAULT 0,
        wrong_assertion INTEGER NOT NULL DEFAULT 0,
        missing INTEGER NOT NULL DEFAULT 0,
        regressed INTEGER NOT NULL DEFAULT 0,
        unrated INTEGER NOT NULL DEFAULT 0,
        cost_usd NUMERIC,
        run_id TEXT,                              -- 冪等キー（NULL 可）。下の部分ユニーク索引により、同じ run_id の再送が 2 行目を作らない（`record_depth_quality_run` の ON CONFLICT (run_id) が使う）
        condition TEXT,                           -- 採点した条件（`store/usage.py::QUALITY_RUN_CONDITIONS` の閉集合）
        executed_from TIMESTAMPTZ,                -- 質問セットを実行した期間。集計（`depth_quality_stats`）は登録時刻 `ts` ではなくこの期間で照会し、期間を持たない行は母集団に入らない
        executed_to TIMESTAMPTZ
    );

CREATE UNIQUE INDEX IF NOT EXISTS idx_depth_quality_runs_run_id ON depth_quality_runs (run_id) WHERE run_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_depth_quality_runs_executed ON depth_quality_runs (executed_from, executed_to);

CREATE TABLE IF NOT EXISTS turn_metrics (
        message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
        conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        user_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
        user_id TEXT NOT NULL,
        world TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL,
        lens TEXT,
        personal BOOLEAN NOT NULL DEFAULT false,
        provider TEXT,
        model TEXT,
        depth_profile TEXT,
        reasoning TEXT,
        app_version TEXT,
        stop_kind TEXT,
        codex_error_code TEXT,
        duration_ms BIGINT,
        phase_prepare_ms BIGINT,
        phase_agent_ms BIGINT,
        phase_post_ms BIGINT,
        input_tokens BIGINT,
        cached_input_tokens BIGINT,
        output_tokens BIGINT,
        reasoning_output_tokens BIGINT,
        parent_input_tokens BIGINT,
        parent_cached_input_tokens BIGINT,
        parent_output_tokens BIGINT,
        parent_reasoning_output_tokens BIGINT,
        child_input_tokens BIGINT,
        child_cached_input_tokens BIGINT,
        child_output_tokens BIGINT,
        child_reasoning_output_tokens BIGINT,
        children_detected INTEGER,
        children_usage_found INTEGER,
        children_usage_missing INTEGER,
        tool_calls_total INTEGER,
        tool_result_bytes_total BIGINT,
        api_rounds_total INTEGER,
        compactions_total INTEGER,
        tool_result_clipped INTEGER,
        context_compactions INTEGER,
        search_truncated INTEGER,
        auto_continues INTEGER,
        duplicate_tool_call INTEGER,
        total_budget_hit BOOLEAN,
        synthesis_truncated BOOLEAN,
        depth_escalated BOOLEAN,
        backend_unavailable_fulltext BOOLEAN,
        backend_unavailable_graph BOOLEAN,
        graph_reingest_required BOOLEAN,
        tool_calls_exhausted BOOLEAN,
        sources_count INTEGER NOT NULL DEFAULT 0,
        investigation_complete BOOLEAN,
        investigation_continuations INTEGER,
        investigation_counts JSONB,
        claims_confirmed INTEGER,
        claims_inferred INTEGER,
        claims_unknown INTEGER,
        claims_unknown_reasons JSONB,
        gate_missing_codes JSONB,
        activity_json JSONB,
        mapping_source TEXT NOT NULL,
        mapping_version INTEGER NOT NULL
    );

ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS cache_write_tokens BIGINT;

ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS cache_write_tokens BIGINT;

ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS parent_cache_write_tokens BIGINT;

ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS child_cache_write_tokens BIGINT;

ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS completion TEXT;

ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS notice_kinds JSONB;

CREATE INDEX IF NOT EXISTS turn_metrics_created_at ON turn_metrics(created_at);

CREATE INDEX IF NOT EXISTS turn_metrics_user_created ON turn_metrics(user_id, created_at);

CREATE INDEX IF NOT EXISTS turn_metrics_conversation ON turn_metrics(conversation_id);

CREATE INDEX IF NOT EXISTS turn_metrics_user_message ON turn_metrics(user_message_id);

CREATE TABLE IF NOT EXISTS turn_tool_stats (
        id BIGSERIAL PRIMARY KEY,
        message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
        agent_index INTEGER NOT NULL,
        role TEXT,
        tool TEXT NOT NULL,
        calls INTEGER NOT NULL DEFAULT 0,
        bytes_total BIGINT,
        max_bytes BIGINT,
        clipped INTEGER,
        truncated INTEGER,
        errors INTEGER,
        ms BIGINT,
        UNIQUE (message_id, agent_index, tool)
    );

ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS call_log_missing INTEGER;

ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS tool_use_verdict TEXT;

ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS tool_zero_nudged BOOLEAN;

ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS opened_docs_count INTEGER;

ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS opened_unknown BOOLEAN;

ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS impact_traced BOOLEAN;

ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS impact_counts JSONB;

CREATE TABLE IF NOT EXISTS turn_call_stats (
        message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
        role TEXT NOT NULL,
        tool TEXT NOT NULL,
        calls INTEGER NOT NULL DEFAULT 0,
        found INTEGER NOT NULL DEFAULT 0,
        ms BIGINT NOT NULL DEFAULT 0,
        errors INTEGER NOT NULL DEFAULT 0,
        truncated INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (message_id, role, tool)
    );

CREATE TABLE IF NOT EXISTS codex_jobs (
        id TEXT PRIMARY KEY,
        key_id BIGINT NOT NULL REFERENCES api_keys(id),
        world TEXT NOT NULL,
        query TEXT,
        scope_paths TEXT[] NOT NULL DEFAULT '{}',
        depth TEXT NOT NULL DEFAULT 'standard',
        status TEXT NOT NULL DEFAULT 'queued',
        error_code TEXT,
        answer TEXT,
        sources JSONB,
        unconfirmed_items JSONB,
        elapsed_ms INTEGER,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        started_at TIMESTAMPTZ,
        finished_at TIMESTAMPTZ,
        expires_at TIMESTAMPTZ
    );

CREATE INDEX IF NOT EXISTS codex_jobs_queued ON codex_jobs(created_at) WHERE status='queued';

CREATE INDEX IF NOT EXISTS codex_jobs_key_id ON codex_jobs(key_id);

CREATE INDEX IF NOT EXISTS codex_jobs_expires_at ON codex_jobs(expires_at) WHERE status IN ('completed','failed','cancelled');

ALTER TABLE codex_jobs ADD COLUMN IF NOT EXISTS investigation JSONB, ADD COLUMN IF NOT EXISTS completion TEXT, ADD COLUMN IF NOT EXISTS stop_kind TEXT;

ALTER TABLE codex_jobs ADD COLUMN IF NOT EXISTS webhook BOOLEAN NOT NULL DEFAULT false;

ALTER TABLE codex_jobs ADD COLUMN IF NOT EXISTS queue_deadline TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS investigation_records (
        message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
        conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        complete BOOLEAN NOT NULL,
        truncated BOOLEAN NOT NULL DEFAULT false,
        manifest JSONB,
        items JSONB NOT NULL DEFAULT '{}',
        coverage JSONB NOT NULL DEFAULT '{}',
        reviews JSONB NOT NULL DEFAULT '[]'       -- 中間の見直し（`investigation_ledger.load_reviews` の正規形の配列）
    );

CREATE INDEX IF NOT EXISTS investigation_records_conversation ON investigation_records(conversation_id);

ALTER TABLE investigation_records ADD COLUMN IF NOT EXISTS detail JSONB NOT NULL DEFAULT '{}';

CREATE TABLE IF NOT EXISTS world_failed_docs (
        world_id TEXT NOT NULL,
        rel TEXT NOT NULL,
        reason TEXT,                               -- 失敗の生の理由（`failure_reasons.describe` で利用者向けに分類する）
        first_failed TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_tried TIMESTAMPTZ NOT NULL DEFAULT now(),
        tries INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (world_id, rel)
    );

