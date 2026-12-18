"""OCR のジョブ・展開し直し・結果のキャッシュ・worker の生存の DDL。`db._SCHEMA` の `USER_SETTINGS_SCHEMA` の直後へ展開される。
設計: docs/design/data.md「PostgreSQL（主な表と役割）」
"""
from __future__ import annotations

OCR_SCHEMA = [
    # 古い形の ocr_jobs（資料フォルダ全体の世代の欄を持つ）と ocr_documents（反映を扱った時刻の欄を持つ）は、
    # 中身を引き継がずに作り直し、展開の回の行も消す。
    """DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('ocr_jobs')
                 AND attname = 'canonical_generation_id' AND NOT attisdropped) THEN
        DROP TABLE ocr_jobs;
        IF to_regclass('ocr_refresh_runs') IS NOT NULL THEN
          DELETE FROM ocr_refresh_runs;
        END IF;
      END IF;
      IF EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('ocr_documents')
                 AND attname = 'reflected_at' AND NOT attisdropped) THEN
        DROP TABLE ocr_documents;
        IF to_regclass('ocr_refresh_runs') IS NOT NULL THEN
          DELETE FROM ocr_refresh_runs;
        END IF;
      END IF;
    END $$""",
    # OCR（任意の視覚観測）: 取り込みとは独立したジョブキュー。仕事の行は文書とその中身のハッシュにひもづく。
    """CREATE TABLE IF NOT EXISTS ocr_jobs (
        id BIGSERIAL PRIMARY KEY,
        world TEXT NOT NULL,
        source_rel_path TEXT NOT NULL,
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
        cache_input_fingerprint TEXT,
        observation_count INTEGER CHECK (observation_count IS NULL OR observation_count >= 0),
        error_code TEXT,
        error_detail TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        finished_at TIMESTAMPTZ
    )""",
    # 同じ内容の原本のコピーは route_input_id が同じになるため、観測の配布先（source_rel_path）を一意性に含めてコピーごとに job を持つ。
    "CREATE UNIQUE INDEX IF NOT EXISTS ocr_jobs_dispatch_key "
    "ON ocr_jobs(world, source_rel_path, source_content_hash, route_input_id, engine_profile_hash)",
    # 急ぎ: rush_until（急ぎの期限）を過ぎていない行は、優先度より先に rush_at（頼んだ時刻）の順で取られる。
    "ALTER TABLE ocr_jobs ADD COLUMN IF NOT EXISTS rush_until TIMESTAMPTZ",
    "ALTER TABLE ocr_jobs ADD COLUMN IF NOT EXISTS rush_at TIMESTAMPTZ",
    "CREATE INDEX IF NOT EXISTS ocr_jobs_leaseable ON ocr_jobs(priority DESC, available_at, id) "
    "WHERE status IN ('queued','leased')",
    "CREATE INDEX IF NOT EXISTS ocr_jobs_rush ON ocr_jobs(rush_at, id) "
    "WHERE rush_until IS NOT NULL AND status IN ('queued','leased')",
    "CREATE INDEX IF NOT EXISTS ocr_jobs_document ON ocr_jobs(world, source_rel_path, status)",
    "CREATE INDEX IF NOT EXISTS ocr_jobs_cache_input ON ocr_jobs(world, engine_profile_hash, cache_input_fingerprint) "
    "WHERE cache_input_fingerprint IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS ocr_jobs_active_profile ON ocr_jobs(engine_profile_hash) "
    "WHERE status IN ('queued','leased')",
    # 仕事 1 件を読むのにかかった時間（画像の準備＋推論・ミリ秒）。取り置きを使った仕事は書かない。
    "ALTER TABLE ocr_jobs ADD COLUMN IF NOT EXISTS processing_ms INTEGER",
    "CREATE INDEX IF NOT EXISTS ocr_jobs_processing_time ON ocr_jobs(engine_profile_hash, finished_at DESC) "
    "WHERE processing_ms IS NOT NULL",
    # 文書ごとの OCR の状態。仕事の行の集まりが変わるたびに change_seq を進め、公開は読んだ change_seq を published_seq に書く。
    """CREATE TABLE IF NOT EXISTS ocr_documents (
        world TEXT NOT NULL,
        source_rel_path TEXT NOT NULL,
        source_content_hash TEXT,
        engine_profile_hash TEXT,
        change_seq BIGINT NOT NULL DEFAULT 1,
        published_seq BIGINT,
        published_hash TEXT,
        published_at TIMESTAMPTZ,
        failed_inputs INTEGER NOT NULL DEFAULT 0 CHECK (failed_inputs >= 0),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (world, source_rel_path)
    )""",
    "CREATE INDEX IF NOT EXISTS ocr_documents_unpublished ON ocr_documents(engine_profile_hash, updated_at) "
    "WHERE published_seq IS DISTINCT FROM change_seq",
    # 取り込み側は「この World 署名の OCR を作り直す」1行を enqueue するだけで、隔離 worker が派生物を決定順に stream して ocr_jobs へ展開する。cursor_rel_path は再起動時の再開位置で、manifest 本文や原本 path は複製しない。
    """CREATE TABLE IF NOT EXISTS ocr_refresh_runs (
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
    )""",
    "CREATE INDEX IF NOT EXISTS ocr_refresh_runs_leaseable ON ocr_refresh_runs(updated_at, id) "
    "WHERE status IN ('queued','leased')",
    "CREATE INDEX IF NOT EXISTS ocr_refresh_runs_world_generation "
    "ON ocr_refresh_runs(world, canonical_generation_id, status)",
    "CREATE INDEX IF NOT EXISTS ocr_refresh_runs_active_profile ON ocr_refresh_runs(engine_profile_hash) "
    "WHERE status IN ('queued','leased')",
    # 同じ World 内の同一前処理画像＋engine profile は先勝ち cache を共有する。payload は engine の生 OCR 行だけで、Evidence ID を持つ Observation Set は job ごとに再構築する。
    """CREATE TABLE IF NOT EXISTS ocr_result_cache (
        world TEXT NOT NULL,
        input_fingerprint TEXT NOT NULL,
        engine_profile_hash TEXT NOT NULL,
        result_hash TEXT NOT NULL,
        result_payload JSONB NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_used_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (world, input_fingerprint, engine_profile_hash)
    )""",
    # FastAPI 本体は Paddle 依存を持たないため、availability は隔離 worker 自身の heartbeat を権威にする。
    """CREATE TABLE IF NOT EXISTS ocr_worker_heartbeats (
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
    )""",
    "CREATE INDEX IF NOT EXISTS ocr_worker_heartbeats_profile_seen "
    "ON ocr_worker_heartbeats(engine_profile_hash, last_seen_at DESC)",
]
