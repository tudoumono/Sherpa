"""LLM の呼び出しの計測・回答への評価・品質の採点・ターンごとの集計の DDL。`db._SCHEMA` の `SITE_SCHEMA` の直後へ展開される。
設計: docs/design/data.md「PostgreSQL（主な表と役割）」
"""
from __future__ import annotations

METRICS_SCHEMA = [
    # チャット以外の LLM 呼び出しの計測。チャット本回答の usage は `messages.answer->'usage'` に残る（二重書き込みなし）。記録は常時（`sherpa/metering.py`）で、suppress() 中だけ記録しない。トークン列は NULLABLE（NULL＝プロバイダが usage を返さなかった「報告不能」・0＝ゼロと報告）。退役した種類（`intent` など）の行も、過去の利用量として消さずに残す。会話の物理削除の前に、その会話の回答の利用量を `kind='chat-deleted'` の行として残す（`store/usage_deleted.py`）。
    """CREATE TABLE IF NOT EXISTS usage_events (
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
    )""",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_ts ON usage_events (ts)",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_conversation_id ON usage_events (conversation_id)",
    # 回答ごとの利用者フィードバック（👍/👎＋定型タグ＋任意の一言）。1 利用者×1 メッセージにつき最新 1 件（再送は上書き）。本文は複製せず message_id で messages を参照する（会話削除に CASCADE で追従）。
    """CREATE TABLE IF NOT EXISTS message_feedback (
        id SERIAL PRIMARY KEY,
        message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
        user_id TEXT NOT NULL,
        rating TEXT NOT NULL CHECK (rating IN ('up','down')),
        tags TEXT[] NOT NULL DEFAULT '{}',
        comment TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (message_id, user_id)
    )""",
    # 外部で採点した品質採点（1 巡 vs 3 巡等の正解付き比較）の集計済みカウント。1 行＝1 採点ラン。質問文・回答本文は列を持たない。`rounds` は比較した巡数（0＝見直しを回さない条件）、`cost_usd` は任意。
    """CREATE TABLE IF NOT EXISTS depth_quality_runs (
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
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_depth_quality_runs_run_id "
    "ON depth_quality_runs (run_id) WHERE run_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_depth_quality_runs_executed "
    "ON depth_quality_runs (executed_from, executed_to)",
    # 集計専用の細い写像表（`turn_metrics`）。1 assistant message = 1 行。正本は `messages.answer` で、本表はそこから再生成できる派生物（`store/turn_metrics.py::metrics_from_answer` が写像元）。`personal` は回答自体が個人の資料を使ったか（`chat_service._used_personal`）で、対応する user 発言は user_message_id で引く。`activity_json` は検証済みの activity（本文・資料名・ツール引数を含まない）を保持する。
    """CREATE TABLE IF NOT EXISTS turn_metrics (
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
        repeated_tool_call INTEGER,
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
    )""",
    # キャッシュへの書き込み量（プロンプトキャッシュの書き込み課金）。NULL＝プロバイダが返さなかった「不明」で、0（書き込みなしと報告）とは別。古い行は NULL のまま。
    "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS cache_write_tokens BIGINT",
    "ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS cache_write_tokens BIGINT",
    "ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS parent_cache_write_tokens BIGINT",
    "ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS child_cache_write_tokens BIGINT",
    # 回答の完了状態（complete/partial/stopped/failed）と注記の種類（閉じた語彙の配列）。古い行は NULL。
    "ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS completion TEXT",
    "ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS notice_kinds JSONB",
    # 同じ条件の調べ直しの回数（古い表の `duplicate_tool_call` は読まない）。古い行は NULL。
    "ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS repeated_tool_call INTEGER",
    "CREATE INDEX IF NOT EXISTS turn_metrics_created_at ON turn_metrics(created_at)",
    "CREATE INDEX IF NOT EXISTS turn_metrics_user_created ON turn_metrics(user_id, created_at)",
    "CREATE INDEX IF NOT EXISTS turn_metrics_conversation ON turn_metrics(conversation_id)",
    "CREATE INDEX IF NOT EXISTS turn_metrics_user_message ON turn_metrics(user_message_id)",
    # 1 ターン×エージェント番号（activity.agents の配列添字）×ツール 1 行。activity の無いターンは行を持たない。
    """CREATE TABLE IF NOT EXISTS turn_tool_stats (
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
    )""",
    # 道具の呼び出しの累計（1 ターン×親/子/判定不能×道具＝1 行・`answer.call_stats` から作る派生物・中身（検索語・資料名）は持たない）。`call_log_missing` は記録の欠けの行数（`call_stats` の無いターンは NULL）。
    "ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS call_log_missing INTEGER",
    # 道具ゼロの促し（`answer.tool_use`）・開いた資料の件数（`call_stats.opened`）・影響一覧の件数（`answer.impact_list`）。無い回答・過去の行は NULL（件数だけで名前・パスは持たない）。
    "ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS tool_use_verdict TEXT",
    "ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS tool_zero_nudged BOOLEAN",
    "ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS opened_docs_count INTEGER",
    "ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS opened_unknown BOOLEAN",
    "ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS impact_traced BOOLEAN",
    "ALTER TABLE turn_metrics ADD COLUMN IF NOT EXISTS impact_counts JSONB",
    """CREATE TABLE IF NOT EXISTS turn_call_stats (
        message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
        role TEXT NOT NULL,
        tool TEXT NOT NULL,
        calls INTEGER NOT NULL DEFAULT 0,
        found INTEGER NOT NULL DEFAULT 0,
        ms BIGINT NOT NULL DEFAULT 0,
        errors INTEGER NOT NULL DEFAULT 0,
        truncated INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (message_id, role, tool)
    )""",
]
