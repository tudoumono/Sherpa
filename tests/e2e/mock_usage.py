from __future__ import annotations

_HEALTH_COMPONENTS_DEFAULT = [
    {"id": "postgres", "label": "PostgreSQL（会話・ユーザー・台帳）", "impact": "down",
     "ok": True, "detail": None, "latency_ms": 4},
    {"id": "neo4j", "label": "Neo4j（ナレッジグラフ・影響分析）", "impact": "degraded",
     "ok": True, "detail": None, "latency_ms": 6},
    {"id": "elasticsearch", "label": "Elasticsearch（全文検索）", "impact": "degraded",
     "ok": True, "detail": None, "latency_ms": 5},
    {"id": "es_search", "label": "全文検索（1 件読めるか）", "impact": "none", "ok": True,
     "detail": "ヒットあり", "latency_ms": 40},
    {"id": "graph_search", "label": "つながりの検索（1 件読めるか）", "impact": "none", "ok": True,
     "detail": "ヒットあり", "latency_ms": 60},
    {"id": "codex", "label": "Codex 調査", "impact": "none", "ok": True, "detail": None, "latency_ms": 900},
    {"id": "embed", "label": "埋め込み（意味での検索）", "impact": "none", "ok": False,
     "detail": "埋め込み用の Ollama に届きません（接続拒否（サービス停止の可能性））", "latency_ms": 50,
     "hint": "埋め込みの接続先とモデル（またはキー）を確認してください（使わない構成なら対応不要）"},
]

# バッチ3（2026-07-03）: GET /admin/usage/stats の既定応答（「利用の傾向」全指標を含む）。
# 空データ描画確認用テストは `usage_stats={"users": [], "totals": {...}, ...}` で丸ごと上書きする。
USAGE_STATS_DEFAULT = {
    "users": [
        {"uid": "admin", "display_name": "管理者", "turns": 12, "conversations": 4, "active_days": 3,
         "last_active": "2026-07-03T09:00:00+00:00",
         "lens": {"impact": 5, "qa": 4, "troubleshoot": 2, "chat": 1},
         "personal_turns": 1, "worlds": ["test"], "logins": 3, "downloads": 5, "uploads": 1, "shares": 1,
         "knowledge_turns": 11, "zero_hit_turns": 3, "zero_hit_rate": 0.2727272727272727},
        {"uid": "sato", "display_name": "佐藤 太郎", "turns": 4, "conversations": 2, "active_days": 2,
         "last_active": "2026-07-02T05:00:00+00:00",
         "lens": {"impact": 0, "qa": 3, "troubleshoot": 0, "chat": 1},
         "personal_turns": 0, "worlds": ["test"], "logins": 1, "downloads": 0, "uploads": 0, "shares": 0,
         "knowledge_turns": 3, "zero_hit_turns": 0, "zero_hit_rate": 0.0},
    ],
    "totals": {"turns": 16, "active_users": 2, "conversations": 6},
    "daily": [
        {"date": "2026-07-01", "turns": 6, "active_users": 2},
        {"date": "2026-07-02", "turns": 4, "active_users": 1},
        {"date": "2026-07-03", "turns": 6, "active_users": 2},
    ],
    "period": {"start": "2026-06-04", "end": "2026-07-03", "days": 30,
               "from": "2026-06-04T00:00:00+09:00", "to": "2026-07-04T00:00:00+09:00"},
    "zero_hit": {"knowledge_turns": 14, "zero_hit_turns": 3, "rate": 0.21428571428571427},
    "worlds": [{"world": "test", "turns": 16}],
    "providers": [
        {"provider": "heuristic", "turns": 10},
        {"provider": "openai", "turns": 4},
        {"provider": "codex", "turns": 2},
    ],
    "heatmap": [
        {"weekday": 1, "hour": 9, "count": 4},
        {"weekday": 1, "hour": 10, "count": 2},
        {"weekday": 3, "hour": 14, "count": 6},
        {"weekday": 5, "hour": 21, "count": 1},
    ],
    "retention": {
        "weekly": [
            {"week_start": "2026-06-22", "active_users": 2},
            {"week_start": "2026-06-29", "active_users": 2},
        ],
        "revisit_rate": 0.5,
    },
    "downloads": {
        "total": 5,
        "daily": [
            {"date": "2026-07-01", "count": 2},
            {"date": "2026-07-02", "count": 0},
            {"date": "2026-07-03", "count": 3},
        ],
    },
    # F3（2026-07-07／2026-07-08 金額表示は撤去）: トークン（入力/出力トークン数のみ）。
    "tokens": {
        "totals": {"turns": 6, "input": 12000, "cached_input": 3000, "cache_write": None, "cache_write_unknown": 0, "output": 1800,
                   "reasoning_output": 900},
        "by_model": [
            {"provider": "codex", "model": "gpt-5.5", "turns": 4, "input": 10000,
             "cached_input": 3000, "cache_write": None, "cache_write_unknown": 0, "output": 1500, "reasoning_output": 900},
            {"provider": "gemini", "model": "gemini-2.5-flash", "turns": 2, "input": 2000,
             "cached_input": 0, "cache_write": None, "cache_write_unknown": 0, "output": 300, "reasoning_output": 0},
        ],
        "by_user": [
            {"uid": "admin", "display_name": "管理者", "turns": 5, "input": 11000,
             "cached_input": 3000, "cache_write": None, "cache_write_unknown": 0, "output": 1600, "reasoning_output": 900},
            {"uid": "sato", "display_name": "佐藤 太郎", "turns": 1, "input": 1000,
             "cached_input": 0, "cache_write": None, "cache_write_unknown": 0, "output": 200, "reasoning_output": 0},
        ],
        "daily": [
            {"date": "2026-07-01", "input": 4000, "output": 600},
            {"date": "2026-07-02", "input": 3000, "output": 400},
            {"date": "2026-07-03", "input": 5000, "output": 800},
        ],
        # S1（2026-07-15-LLMオーケストレーション実装計画.md §3）: 用途別（kind）内訳。chat 行は
        # by_model と同じ由来（messages.answer->'usage'）・chat-plan/embed は usage_events 由来。
        # embed 行は Gemini（batchEmbedContents は usage を返さない）＝全トークン null で
        # 「—」描画（fmtTokOrDash）を実演する。
        "by_kind": [
            # chat 行は messages.answer->'usage' 由来で所要時間を持たない（API 契約＝常に None/None/0）
            {"kind": "chat", "provider": "codex", "model": "gpt-5.5", "calls": 4, "input": 10000,
             "cached_input": 3000, "cache_write": None, "cache_write_unknown": 0, "output": 1500, "reasoning_output": 900,
             "elapsed_ms_total": None, "elapsed_ms_avg": None, "elapsed_n": 0},
            {"kind": "chat", "provider": "gemini", "model": "gemini-2.5-flash", "calls": 2, "input": 2000,
             "cached_input": 0, "cache_write": None, "cache_write_unknown": 0, "output": 300, "reasoning_output": 0,
             "elapsed_ms_total": None, "elapsed_ms_avg": None, "elapsed_n": 0},
            {"kind": "chat-plan", "provider": "openai", "model": "gpt-4o-mini", "calls": 3,
             "input": 450, "cached_input": 0, "cache_write": None, "cache_write_unknown": 0, "output": 60, "reasoning_output": 0,
             "elapsed_ms_total": 900, "elapsed_ms_avg": 300.0, "elapsed_n": 3},
            {"kind": "embed", "provider": "gemini", "model": "gemini-embedding-001", "calls": 2,
             "input": None, "cached_input": None, "cache_write": None, "cache_write_unknown": 0, "output": None, "reasoning_output": None,
             "elapsed_ms_total": None, "elapsed_ms_avg": None, "elapsed_n": 0},
        ],
        # ユーザー別 × 用途別内訳。chat 行は by_user と同じ材料（admin は by_user と一致させる）。
        # user_id の無い呼び出しは含まれないため、同一 kind の合計は by_kind 以下になりうる。
        "by_user_kind": [
            {"uid": "admin", "display_name": "管理者", "kind": "chat", "calls": 5, "input": 11000,
             "cached_input": 3000, "cache_write": None, "cache_write_unknown": 0, "output": 1600, "reasoning_output": 900,
             "elapsed_ms_total": None, "elapsed_ms_avg": None, "elapsed_n": 0},
            {"uid": "admin", "display_name": "管理者", "kind": "chat-plan", "calls": 3, "input": 450,
             "cached_input": 0, "cache_write": None, "cache_write_unknown": 0, "output": 60, "reasoning_output": 0,
             "elapsed_ms_total": 900, "elapsed_ms_avg": 300.0, "elapsed_n": 3},
            {"uid": "sato", "display_name": "佐藤 太郎", "kind": "chat", "calls": 1, "input": 1000,
             "cached_input": 0, "cache_write": None, "cache_write_unknown": 0, "output": 200, "reasoning_output": 0,
             "elapsed_ms_total": None, "elapsed_ms_avg": None, "elapsed_n": 0},
        ],
    },
    # 会話あたりの user ターン数（avg/median/max/p90）と Codex resume 継続率
    "conversation_turns": {"avg": 3.0, "median": 2.0, "max": 6, "p90": 5.0,
                           "session_eligible": 4, "session_recorded": 2},
    "resume_rate": 0.5,
    # ターンの終了理由の分布（`sherpa/stop_kind.py` の 8 値＋'unknown'）と利用者の明示停止数
    "stop_kinds": [
        {"stop_kind": "completed", "turns": 14},
        {"stop_kind": "budget", "turns": 2},
        {"stop_kind": "unknown", "turns": 1},
    ],
    "stopped_turns": 1,
    # 回答の完了状態（complete/partial/stopped/failed＋旧形式の unknown）の分布
    "completions": [
        {"completion": "complete", "turns": 12},
        {"completion": "partial", "turns": 3},
        {"completion": "unknown", "turns": 1},
    ],
    # STAT-4 U1: 回答時間（duration_ms）の分布。全体＋経路（provider）別。
    "response_time": {
        "overall": {"provider": None, "avg": 4200.0, "median": 3800.0, "max": 9000, "p90": 9000.0, "n": 6},
        "by_provider": [
            {"provider": "codex", "avg": 4500.0, "median": 4000.0, "max": 9000, "p90": 9000.0, "n": 4},
            {"provider": "gemini", "avg": 3500.0, "median": 3500.0, "max": 4000, "p90": 4000.0, "n": 2},
        ],
    },
    # 2026-09-12-利用統計の拡充2.md §2 (b): 会話ごとの補助 AI 使用量
    # （トークン合計降順で上位20件・タイトル/本文は含まない）。
    "conversations_top": [
        {"conversation_id": 501, "uid": "admin", "display_name": "管理者", "world": "test",
         "user_turns": 3, "response_time_avg_ms": 4500.0,
         "kinds": [
             {"kind": "chat", "calls": 3, "input": 8000, "cached_input": 2000, "cache_write": None, "cache_write_unknown": 0, "output": 1200,
              "reasoning_output": 900, "elapsed_ms_total": None, "elapsed_ms_avg": None, "elapsed_n": 0},
             {"kind": "chat-plan", "calls": 3, "input": 450, "cached_input": 0, "cache_write": None, "cache_write_unknown": 0, "output": 60,
              "reasoning_output": 0, "elapsed_ms_total": 900, "elapsed_ms_avg": 300.0, "elapsed_n": 3},
         ]},
        {"conversation_id": 502, "uid": "sato", "display_name": "佐藤 太郎", "world": "test",
         "user_turns": 1, "response_time_avg_ms": 3500.0,
         "kinds": [
             {"kind": "chat", "calls": 1, "input": 1000, "cached_input": 0, "cache_write": None, "cache_write_unknown": 0, "output": 200,
              "reasoning_output": 0, "elapsed_ms_total": None, "elapsed_ms_avg": None, "elapsed_n": 0},
         ]},
    ],
    # 内部制限の打ち切り分布（`InvestigationState.limits`・経路別・制限そのものは変えない計測専用）。
    "tool_calls": {"turns": 0, "missing": 0, "tools": [], "nudged_turns": 0, "nudged_then_used": 0,
                   "no_tool_use_turns": 0, "opened_docs": 0, "opened_unknown_turns": 0},
    "impact": {"traced_turns": 0, "untraced_turns": 0, "candidate": 0, "inspected": 0, "used": 0,
               "unmapped": 0, "more": 0, "hidden": 0},
    "limits": {
        "by_provider": [
            {"provider": "codex", "turns": 10,
             "tool_result_clipped_turns": 3, "tool_result_clipped_total": 5,
             "total_budget_hit_turns": 1,
             "context_compactions_turns": None, "context_compactions_total": None,
             "synthesis_truncated_turns": None, "depth_escalated_turns": None,
             "search_truncated_turns": 4, "search_truncated_total": 9,
             "auto_continues_turns": 2, "auto_continues_total": 3,
             "repeated_tool_call_turns": 2, "repeated_tool_call_total": 4,
             "tool_calls_exhausted_turns": 1,
             "backend_unavailable_fulltext_turns": 1, "backend_unavailable_graph_turns": 2,
             "graph_reingest_required_turns": 1},
            {"provider": "openai", "turns": 6,
             "tool_result_clipped_turns": 0, "tool_result_clipped_total": 0,
             "total_budget_hit_turns": 0,
             "context_compactions_turns": 1, "context_compactions_total": 1,
             "synthesis_truncated_turns": 1, "depth_escalated_turns": 0,
             "search_truncated_turns": 0, "search_truncated_total": 0,
             "auto_continues_turns": 0, "auto_continues_total": 0,
             "repeated_tool_call_turns": None, "repeated_tool_call_total": None,
             "tool_calls_exhausted_turns": None,
             "backend_unavailable_fulltext_turns": 0, "backend_unavailable_graph_turns": 0,
             "graph_reingest_required_turns": 0},
        ],
    },
    # 巡別記録（chat-round・表示専用）の深さ×経路別/巡番号別の活動量。
    "rounds": {
        "by_depth_provider": [
            {"depth_profile": "deep", "provider": "codex", "rounds": 8,
             "citations_delta_total": 12.0, "citations_delta_avg": 1.5,
             "elapsed_ms_total": 9600, "elapsed_ms_avg": 1200.0, "elapsed_n": 8,
             "input_tokens": 4000, "output_tokens": 800, "tokens_n": 8,
             "claims": {"confirmed": 5, "inferred": 2, "unknown": 1},
             "reason_codes": {"budget": 1},
             "limits": {"tool_result_clipped": 2, "auto_continues": 1},
             "verdicts": {"insufficient": 4, "sufficient": 4},
             "stops": {"rerun": 4, "sufficient": 4},
             "missing_codes": {"unexplored": 3, "insufficient": 1, "source_missing": 2}},
        ],
        "by_round": [
            {"depth_profile": "deep", "provider": "codex", "round_no": 1, "rounds": 4,
             "citations_delta_total": 5.0, "citations_delta_avg": 1.25,
             "elapsed_ms_total": 4800, "elapsed_ms_avg": 1200.0, "elapsed_n": 4,
             "input_tokens": 2000, "output_tokens": 400, "tokens_n": 4,
             "claims": {"confirmed": 2, "inferred": 1, "unknown": 1},
             "reason_codes": {"budget": 1},
             "limits": {"tool_result_clipped": 1},
             "verdicts": {"insufficient": 4},
             "stops": {"rerun": 4},
             "missing_codes": {"unexplored": 2, "insufficient": 1}},
            {"depth_profile": "deep", "provider": "codex", "round_no": 2, "rounds": 4,
             "citations_delta_total": 7.0, "citations_delta_avg": 1.75,
             "elapsed_ms_total": 4800, "elapsed_ms_avg": 1200.0, "elapsed_n": 4,
             "input_tokens": 2000, "output_tokens": 400, "tokens_n": 4,
             "claims": {"confirmed": 3, "inferred": 1, "unknown": 0},
             "reason_codes": {},
             "limits": {"tool_result_clipped": 1, "auto_continues": 1},
             "verdicts": {"sufficient": 4},
             "stops": {"sufficient": 4},
             "missing_codes": {"unexplored": 1}},
        ],
        "round_distribution": [
            {"depth_profile": "deep", "provider": "codex", "rounds_reached": 2, "turns": 4},
        ],
        "unmatched_rounds": 0,
        "reason_codes": {
            "final": [
                {"depth_profile": "deep", "provider": "codex", "reason_code": "budget", "claims": 1},
            ],
            "rounds": [
                {"depth_profile": "deep", "provider": "codex", "reason_code": "budget", "claims": 1},
            ],
        },
    },
    # 品質採点（1巡 vs 3巡等の正解付き比較）の条件×巡数別集計。
    "quality_runs": {
        "period": {"start": "2026-06-04", "end": "2026-07-03", "days": 30,
                   "from": "2026-06-04T00:00:00+09:00", "to": "2026-07-04T00:00:00+09:00"},
        "by_rounds": [
            {"condition": "main", "rounds": 0, "runs": 3, "correct": 2, "wrong_assertion": 1,
             "missing": 0, "regressed": 0, "unrated": 0, "cost_usd_total": 0.12},
            {"condition": "depth2-deep", "rounds": 3, "runs": 2, "correct": 2, "wrong_assertion": 0,
             "missing": 0, "regressed": 0, "unrated": 0, "cost_usd_total": 0.36},
        ],
    },
}
