"""Codex ジョブ・調査台帳の記録・取り込みで失敗した文書の DDL。`db._SCHEMA` の末尾へ展開される。
設計: docs/design/data.md「PostgreSQL（主な表と役割）」
"""
from __future__ import annotations

JOBS_SCHEMA = [
    # Codex ジョブ（外部 API の非同期 Codex 実行）。再起動後も追える永続ジョブ（`sherpa/store/codex_jobs.py` が唯一の読み書き窓口）。`status` は queued/running/completed/failed/cancelled/expired の 6 値（CHECK 制約は持たない）。結果（質問文・回答・出典・未確認項目）は `finished_at` から 7 日（`expires_at`）を過ぎたら `status='expired'` にして NULL へ消す（`codex_jobs.py::expire_due_jobs`/照会時の遅延判定）。
    """CREATE TABLE IF NOT EXISTS codex_jobs (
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
    )""",
    # 待ちジョブの取り出し（古い順）・鍵単位の一覧・期限切れ掃除がそれぞれ使う索引。
    "CREATE INDEX IF NOT EXISTS codex_jobs_queued ON codex_jobs(created_at) WHERE status='queued'",
    "CREATE INDEX IF NOT EXISTS codex_jobs_key_id ON codex_jobs(key_id)",
    "CREATE INDEX IF NOT EXISTS codex_jobs_expires_at ON codex_jobs(expires_at) WHERE status IN ('completed','failed','cancelled')",
    # ジョブ結果に載せる調査台帳の記録。本体（`answer` 等）と同じ 7 日保存で、`expire_due_jobs`/`expire_job_if_due` が一緒に NULL へ消す。
    "ALTER TABLE codex_jobs ADD COLUMN IF NOT EXISTS investigation JSONB, ADD COLUMN IF NOT EXISTS completion TEXT, ADD COLUMN IF NOT EXISTS stop_kind TEXT",
    # 終了通知を受付時に希望したか（通知先は送信時に鍵から読む）。
    "ALTER TABLE codex_jobs ADD COLUMN IF NOT EXISTS webhook BOOLEAN NOT NULL DEFAULT false",
    "ALTER TABLE codex_jobs ADD COLUMN IF NOT EXISTS method_id TEXT, ADD COLUMN IF NOT EXISTS method_revision TEXT",
    "ALTER TABLE codex_jobs ADD COLUMN IF NOT EXISTS queue_deadline TIMESTAMPTZ",
    # 取り出した回答のワーカーの名前（持ち主）。終わった後も消さない。持ち主が空か死んでいる実行中のジョブは回収が `failed(interrupted)` にする。
    "ALTER TABLE codex_jobs ADD COLUMN IF NOT EXISTS claimed_by TEXT",
    # 範囲の「全体」（明示の値）。`scope_paths` が空で `scope_all` も偽なら未選択（共有資料を見ない）。
    "ALTER TABLE codex_jobs ADD COLUMN IF NOT EXISTS scope_all BOOLEAN NOT NULL DEFAULT false",
    "CREATE INDEX IF NOT EXISTS codex_jobs_running ON codex_jobs(claimed_by) WHERE status='running'",
    # 調査台帳の記録。1 assistant message = 0〜1 行（台帳ゲートが実際に走ったターンだけ・`sherpa/providers/codex/provider.py::_investigation_record_payload`/`sherpa/chat_service.py` が assistant message 保存の直後に書く）。manifest/items/coverage は投稿時点の調査台帳の正規形をそのまま写したもので、本文・資料名は運ばない。`messages.trace` には入れない（JSONB の肥大を避けて分離する）。
    """CREATE TABLE IF NOT EXISTS investigation_records (
        message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
        conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        complete BOOLEAN NOT NULL,
        truncated BOOLEAN NOT NULL DEFAULT false,
        manifest JSONB,
        items JSONB NOT NULL DEFAULT '{}',
        coverage JSONB NOT NULL DEFAULT '{}',
        reviews JSONB NOT NULL DEFAULT '[]'       -- 中間の見直し（`investigation_ledger.load_reviews` の正規形の配列）
    )""",
    "CREATE INDEX IF NOT EXISTS investigation_records_conversation "
    "ON investigation_records(conversation_id)",
    # 調査記録の補足（落とした内訳 `dropped`・検索語と読んだ範囲 `coverage`・見直しの読み取りの省略 `reviews_report`）。
    "ALTER TABLE investigation_records ADD COLUMN IF NOT EXISTS detail JSONB NOT NULL DEFAULT '{}'",
    # 取り込みで失敗（縮退）した文書の一覧。資料フォルダを全体で作り直した run が置き換え、変化の無い更新では変えない。
    """CREATE TABLE IF NOT EXISTS world_failed_docs (
        world_id TEXT NOT NULL,
        rel TEXT NOT NULL,
        reason TEXT,                               -- 失敗の生の理由（`failure_reasons.describe` で利用者向けに分類する）
        first_failed TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_tried TIMESTAMPTZ NOT NULL DEFAULT now(),
        tries INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (world_id, rel)
    )""",
]
