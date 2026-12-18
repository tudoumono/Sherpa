"""管理画面の利用統計（`usage_stats`）の組み立て。"""
from __future__ import annotations

from ... import answer_shape, stop_kind
from . import base, conv_sql, quality, round_sql, turn_sql, vocab


_USAGE_AUDIT_ACTIONS = ("auth.login", "document.downloaded", "workspace.file_uploaded", "share.created")

# chat.turn 監査の detail.provider を集計側でも allowlist で畳み込む。store は他の sherpa.* を import しないため `sherpa.agents.AGENT_PROVIDERS` の値をここに複製している（変更時は合わせて確認する）。
_USAGE_KNOWN_PROVIDERS = ("heuristic", "codex", "openai", "gemini", "bedrock", "ollama", "simple")


def _usage_activity_rows(c, start_ts, end_exclusive_ts) -> dict:
    """利用者・日ごと・監査・利用者の表・資料フォルダ・経路の行を、この順に `usage_turns` と監査から引く。"""
    user_rows = c.execute(
        "SELECT user_id AS uid, "
        "  COUNT(*) AS turns, "
        "  COUNT(DISTINCT conversation_id) AS conversations, "
        "  COUNT(DISTINCT turn_jst::date) AS active_days, "
        "  MAX(turn_created_at) AS last_active, "
        "  COUNT(*) FILTER (WHERE lens='impact') AS lens_impact, "
        "  COUNT(*) FILTER (WHERE lens='qa') AS lens_qa, "
        "  COUNT(*) FILTER (WHERE lens='troubleshoot') AS lens_troubleshoot, "
        "  COUNT(*) FILTER (WHERE lens='chat') AS lens_chat, "
        "  COUNT(*) FILTER (WHERE lens='investigate') AS lens_investigate, "
        "  COUNT(*) FILTER (WHERE lens='author') AS lens_author, "
        "  COUNT(*) FILTER (WHERE user_personal) AS personal_turns, "
        "  ARRAY_REMOVE(ARRAY_AGG(DISTINCT version COLLATE \"C\"), NULL) AS worlds, "
        "  COUNT(*) FILTER (WHERE lens IS NOT NULL AND lens != 'chat') AS knowledge_turns, "
        "  COUNT(*) FILTER (WHERE lens IS NOT NULL AND lens != 'chat' AND "
        "    sources_count = 0) AS zero_hit_turns "
        "FROM usage_turns "
        "GROUP BY user_id "
        "ORDER BY turns DESC, user_id",
    ).fetchall()
    daily_rows = c.execute(
        "SELECT turn_jst::date AS date, "
        "  COUNT(*) AS turns, COUNT(DISTINCT user_id) AS active_users "
        "FROM usage_turns GROUP BY 1 ORDER BY 1",
    ).fetchall()
    audit_rows = c.execute(
        "SELECT actor_user_id AS uid, action, COUNT(*) AS n FROM audit_log "
        "WHERE created_at >= %s AND created_at < %s AND action = ANY(%s) "
        "  AND actor_user_id IS NOT NULL "
        "GROUP BY actor_user_id, action",
        (start_ts, end_exclusive_ts, list(_USAGE_AUDIT_ACTIONS)),
    ).fetchall()
    name_rows = c.execute("SELECT uid, display_name FROM users").fetchall()
    world_rows = c.execute(
        "SELECT version AS world, COUNT(*) AS turns FROM usage_turns "
        "WHERE version IS NOT NULL "
        "GROUP BY version ORDER BY turns DESC, version",
    ).fetchall()
    provider_rows = c.execute(
        "SELECT CASE WHEN detail->>'provider' = ANY(%s) THEN detail->>'provider' ELSE 'unknown' END AS provider, "
        "  COUNT(*) AS n FROM audit_log "
        "WHERE created_at >= %s AND created_at < %s AND action='chat.turn' "
        "GROUP BY provider ORDER BY n DESC",
        (list(_USAGE_KNOWN_PROVIDERS), start_ts, end_exclusive_ts),
    ).fetchall()
    return {"user_rows": user_rows, "daily_rows": daily_rows, "audit_rows": audit_rows,
            "name_rows": name_rows, "world_rows": world_rows, "provider_rows": provider_rows}


def _usage_outcome_rows(c, start_ts, end_exclusive_ts) -> dict:
    """終了理由・完了・道具の呼び出し・影響・打ち切り・停止・時間帯・再訪・ダウンロードの行を、この順に引く。"""
    # 終了理由（`usage_turns.stop_kind`・`stop_kind.py` の8値）の分布。`usage_turns` 経由にして `turns`/`stopped_turns` と同じ `turn_created_at` 境界を使う。`answer IS NOT NULL` で assistant 返答が存在するターンだけに絞り（停止・実行中のターンが 'unknown' に混入して `stopped_turns` と二重計上になるのを避ける）、`stopped_by_user` は除く。allowlist（`stop_kind.STOP_KINDS`）外の値は 'unknown' へ畳み込み、確認カード（lens='clarify'）は母数から外す。
    stop_kind_rows = c.execute(turn_sql._STOP_KINDS_SQL, (list(stop_kind.STOP_KINDS),)).fetchall()
    completion_rows = c.execute(turn_sql._COMPLETIONS_SQL, (list(answer_shape.COMPLETIONS),)).fetchall()
    # 道具の呼び出しの累計（`turn_call_stats`・`call_stats` の無い過去のターンは行が無く、数字は変わらない）。
    call_stat_rows = c.execute(turn_sql._CALL_STATS_SQL).fetchall()
    call_meta_row = c.execute(turn_sql._CALL_META_SQL).fetchone()
    tool_use_row = c.execute(turn_sql._TOOL_USE_SQL).fetchone()
    impact_row = c.execute(turn_sql._IMPACT_SQL).fetchone()
    # limits（「打ち切りの内訳」・経路別）: `stop_kind_rows` から `stopped_by_user` の除外だけを外した母集団（停止ターンで当たった制限も残す）に、`answer->'usage'->>'provider'` 別の集計を足す。
    limits_rows = c.execute(
        "SELECT COALESCE(provider, 'unknown') AS provider, "
        "  COUNT(*) AS turns, " + turn_sql._turn_limits_select_cols() + " "
        "FROM usage_turns "
        "WHERE message_id IS NOT NULL "
        "  AND lens IS DISTINCT FROM 'clarify' "
        "GROUP BY 1 ORDER BY turns DESC, provider",
    ).fetchall()
    # 利用者停止（`stopped_by_user`）は上の分布から除き、監査 `chat.turn`（`detail.stopped=true`）から別途数える（`_stopped_turns_sql`・`turns`/`stop_kinds` と同じ `turn_created_at` 境界）。`audit_log` は削除伝播の対象外のため、`conversations` と JOIN して `turns`/`stop_kinds` と同じ母集団（`deleted_at IS NULL AND origin='own'`）に絞る。`resource_id` は `chat.turn` 監査の書込側が常に `f"conv:{conversation_id}"` 形式で書く。
    stopped_turns_row = c.execute(
        turn_sql._stopped_turns_sql(), (start_ts, end_exclusive_ts)
    ).fetchone()
    heatmap_rows = c.execute(
        "SELECT EXTRACT(DOW FROM turn_jst)::int AS weekday, "
        "  EXTRACT(HOUR FROM turn_jst)::int AS hour, "
        "  COUNT(*) AS n "
        "FROM usage_turns GROUP BY weekday, hour",
    ).fetchall()
    # 定着指標: 週ごとのアクティブ人数と、翌週（7 日後）も続けた人数を SQL が返す。
    retention_rows = c.execute(
        "WITH w AS (SELECT DISTINCT user_id, date_trunc('week', turn_jst)::date AS wk FROM usage_turns) "
        "SELECT a.wk AS week_start, COUNT(*) AS active_users, "
        "  EXISTS (SELECT 1 FROM w x WHERE x.wk = a.wk + 7) AS has_next, "
        "  COUNT(*) FILTER (WHERE EXISTS (SELECT 1 FROM w b WHERE b.user_id = a.user_id "
        "    AND b.wk = a.wk + 7)) AS revisited "
        "FROM w a GROUP BY a.wk ORDER BY a.wk",
    ).fetchall()
    download_daily_rows = c.execute(
        "SELECT (created_at AT TIME ZONE 'Asia/Tokyo')::date AS date, COUNT(*) AS n FROM audit_log "
        "WHERE created_at >= %s AND created_at < %s AND action='document.downloaded' "
        "GROUP BY date ORDER BY date",
        (start_ts, end_exclusive_ts),
    ).fetchall()
    return {"stop_kind_rows": stop_kind_rows, "completion_rows": completion_rows,
            "call_stat_rows": call_stat_rows, "call_meta_row": call_meta_row, "tool_use_row": tool_use_row,
            "impact_row": impact_row, "limits_rows": limits_rows, "stopped_turns_row": stopped_turns_row,
            "heatmap_rows": heatmap_rows, "retention_rows": retention_rows,
            "download_daily_rows": download_daily_rows}


def _usage_token_rows(c, start_ts, end_exclusive_ts) -> dict:
    """一時表 `usage_tokens` を作ってトークンの 3 本を引いた後に一時表 `usage_ev` を作り、呼び出しの 2 本を引く。"""
    # トークン使用量を provider/model 別・上位ユーザー別・日別で集計する（金額換算はしない・トークンを持たないターンは除外）。消した会話の分も含む（`_build_usage_tokens`）。
    turn_sql._build_usage_tokens(c, start_ts, end_exclusive_ts)
    token_model_rows = c.execute(
        "SELECT provider, model, " + turn_sql._turn_token_sum_cols() + " FROM usage_tokens "
        "GROUP BY provider, model ORDER BY input DESC, output DESC",
    ).fetchall()
    token_user_rows = c.execute(
        "SELECT user_id AS uid, " + turn_sql._turn_token_sum_cols() + " FROM usage_tokens "
        "GROUP BY user_id ORDER BY (SUM(input) + SUM(output)) DESC, user_id",
    ).fetchall()
    token_daily_rows = c.execute(
        "SELECT day AS date, SUM(input) AS input, SUM(output) AS output "
        "FROM usage_tokens GROUP BY day ORDER BY day",
    ).fetchall()
    # チャット以外の LLM 呼び出し（グラフ抽出・概念候補提案・埋め込み・admin グラフ質問・VLM）を kind 別に集計する。usage_events は kind='chat' を含まず（chat は token_model_rows から合成）、kind='chat-round'・'chat-deleted' も除く（二重に足さない）。elapsed_ms が NULL の行は集計から除く（COUNT(列)＝`elapsed_n`）。
    conv_sql._build_usage_events(c, start_ts, end_exclusive_ts)
    usage_event_rows = c.execute(
        "SELECT " + conv_sql._EV_KIND_COLS.format(keys="kind, provider, model") + " "
        "FROM usage_ev GROUP BY kind, provider, model ORDER BY kind, input DESC NULLS LAST",
    ).fetchall()
    # ユーザー別×用途別（kind）内訳（usage_events 側）。`user_id IS NOT NULL` で絞る（匿名呼び出しは by_kind 側でのみ集計）。
    usage_event_user_kind_rows = c.execute(
        "SELECT " + conv_sql._EV_KIND_COLS.format(keys="user_id AS uid, kind") + " "
        "FROM usage_ev WHERE user_id IS NOT NULL GROUP BY user_id, kind ORDER BY user_id, kind",
    ).fetchall()
    return {"token_model_rows": token_model_rows, "token_user_rows": token_user_rows,
            "token_daily_rows": token_daily_rows, "usage_event_rows": usage_event_rows,
            "usage_event_user_kind_rows": usage_event_user_kind_rows}


def _usage_conversation_round_rows(c, start_ts, end_exclusive_ts) -> dict:
    """回答時間・会話・巡・最終の主張を集計する（`_usage_token_rows` が `usage_ev` を作った後に呼ぶ）。"""
    # 回答時間（`duration_ms`）の分布・会話あたりの user ターン数分布・resume_rate・会話ごとの補助 AI 使用量の上位。いずれも SQL が集計する。
    response_time = conv_sql._response_time_from_sql(c, start_ts, end_exclusive_ts)
    conv_sql._build_usage_conversations(c)
    conversation_turns, resume_rate = conv_sql._conversation_turn_stats_from_sql(c)
    conversations_top = conv_sql._conversations_top_from_sql(c, limit=20)
    # 巡別記録（`chat-round`）の表示専用集計: 深さ（`answer->'usage'->>'depth_profile'`）×経路（provider）別の巡数分布・活動量・主張の区分/理由コード内訳。期間境界は `_build_usage_rounds` の「所属する user ターン」基準。
    round_sql._build_usage_rounds(c, start_ts)
    rounds_stats = round_sql._round_stats_from_sql(c)
    # 最終回答の主張のうち不明（`status='unknown'`）の理由コード分布（主張単位）。深さ・経路別に数え、巡別（chat-round）の集計とは別軸。
    final_reasons, final_missing = round_sql._final_claims_from_sql(c)
    return {"response_time": response_time, "conversation_turns": conversation_turns,
            "resume_rate": resume_rate, "conversations_top": conversations_top,
            "rounds_stats": rounds_stats, "final_reasons": final_reasons, "final_missing": final_missing}


def _usage_user_section(activity: dict, display_names: dict) -> dict:
    """利用者ごとの行と期間の合計・日ごと・ゼロ件・資料フォルダ・経路の節を作る。"""
    user_rows = activity["user_rows"]
    daily_rows = activity["daily_rows"]
    audit_rows = activity["audit_rows"]
    world_rows = activity["world_rows"]
    provider_rows = activity["provider_rows"]
    _aux_key = {"auth.login": "logins", "document.downloaded": "downloads",
                "workspace.file_uploaded": "uploads", "share.created": "shares"}
    aux_by_uid: dict[str, dict] = {}
    for r in audit_rows:
        d = aux_by_uid.setdefault(r["uid"], {"logins": 0, "downloads": 0, "uploads": 0, "shares": 0})
        key = _aux_key.get(r["action"])
        if key:
            d[key] = r["n"]

    users = []
    total_turns = 0
    total_conversations = 0
    total_knowledge_turns = 0
    total_zero_hit_turns = 0
    for r in user_rows:
        uid = r["uid"]
        turns = r["turns"] or 0
        conversations = r["conversations"] or 0
        knowledge_turns = r["knowledge_turns"] or 0
        zero_hit_turns = r["zero_hit_turns"] or 0
        total_turns += turns
        total_conversations += conversations
        total_knowledge_turns += knowledge_turns
        total_zero_hit_turns += zero_hit_turns
        aux = aux_by_uid.get(uid, {"logins": 0, "downloads": 0, "uploads": 0, "shares": 0})
        users.append({
            "uid": uid,
            "display_name": display_names.get(uid) or uid,
            "turns": turns,
            "conversations": conversations,
            "active_days": r["active_days"] or 0,
            "last_active": r["last_active"],
            "lens": {
                "impact": r["lens_impact"] or 0,
                "qa": r["lens_qa"] or 0,
                "troubleshoot": r["lens_troubleshoot"] or 0,
                "chat": r["lens_chat"] or 0,
                "investigate": r["lens_investigate"] or 0,
                "author": r["lens_author"] or 0,
            },
            "personal_turns": r["personal_turns"] or 0,
            "worlds": sorted(r["worlds"] or []),
            "logins": aux["logins"],
            "downloads": aux["downloads"],
            "uploads": aux["uploads"],
            "shares": aux["shares"],
            "knowledge_turns": knowledge_turns,
            "zero_hit_turns": zero_hit_turns,
            "zero_hit_rate": (zero_hit_turns / knowledge_turns) if knowledge_turns > 0 else None,
        })
    totals = {"turns": total_turns, "active_users": len(users), "conversations": total_conversations}
    daily = [{"date": str(r["date"]), "turns": r["turns"] or 0, "active_users": r["active_users"] or 0}
            for r in daily_rows]
    # フロントの日別チャートはこの範囲でゼロ埋め描画する。`period` は `_usage_period` が組み立て済み（`end` は含む終了日・実際に使った半開区間は `from`/`to`）。

    zero_hit = {
        "knowledge_turns": total_knowledge_turns,
        "zero_hit_turns": total_zero_hit_turns,
        "rate": (total_zero_hit_turns / total_knowledge_turns) if total_knowledge_turns > 0 else None,
    }
    worlds_usage = [{"world": r["world"], "turns": r["turns"] or 0} for r in world_rows]
    # allowlist 外/NULL の畳み込みは SQL 側（CASE式・GROUP BY）で完結する。
    providers_usage = [{"provider": r["provider"], "turns": r["n"] or 0} for r in provider_rows]
    return {"users": users, "totals": totals, "daily": daily, "zero_hit": zero_hit,
            "worlds": worlds_usage, "providers": providers_usage}


def _usage_outcome_section(outcome: dict) -> dict:
    """時間帯・終了理由・停止・完了・打ち切り・道具の呼び出し・影響・再訪・ダウンロードの節を作る。"""
    stop_kind_rows = outcome["stop_kind_rows"]
    completion_rows = outcome["completion_rows"]
    call_stat_rows = outcome["call_stat_rows"]
    call_meta_row = outcome["call_meta_row"]
    tool_use_row = outcome["tool_use_row"]
    impact_row = outcome["impact_row"]
    limits_rows = outcome["limits_rows"]
    stopped_turns_row = outcome["stopped_turns_row"]
    heatmap_rows = outcome["heatmap_rows"]
    retention_rows = outcome["retention_rows"]
    download_daily_rows = outcome["download_daily_rows"]
    heatmap = [{"weekday": r["weekday"], "hour": r["hour"], "count": r["n"] or 0} for r in heatmap_rows]
    # 終了理由の分布＋利用者停止の件数。
    stop_kinds = [{"stop_kind": r["stop_kind"], "turns": r["n"] or 0} for r in stop_kind_rows]
    stopped_turns = (stopped_turns_row["n"] or 0) if stopped_turns_row else 0
    completions = [{"completion": r["completion"], "turns": r["n"] or 0} for r in completion_rows]

    # limits（「打ち切りの内訳」・経路別・行=provider の list）。`*_turns`＝回数系は1回以上・bool系は真だったターン数、`*_total`＝回数系の合計回数。
    by_provider_limits = [vocab._usage_limits_provider_row(r) for r in limits_rows]
    limits_stats = {"by_provider": by_provider_limits}
    tool_calls = turn_sql._tool_calls_stats(call_stat_rows, call_meta_row, tool_use_row)
    impact_stats = {f: int((impact_row or {}).get(f) or 0) for f in turn_sql._IMPACT_FIELDS}

    # 定着指標: JST 週（月曜始まり）ごとのアクティブユーザー集合→週次人数の推移＋連続週ペアの再訪率。
    den = sum(r["active_users"] for r in retention_rows if r["has_next"])
    num = sum(r["revisited"] for r in retention_rows if r["has_next"])
    retention = {"weekly": [{"week_start": r["week_start"].isoformat(), "active_users": r["active_users"]}
                            for r in retention_rows],
                 "revisit_rate": (num / den) if den > 0 else None}

    download_daily = [{"date": str(r["date"]), "count": r["n"] or 0} for r in download_daily_rows]
    downloads = {"total": sum(r["count"] for r in download_daily), "daily": download_daily}
    return {"heatmap": heatmap, "stop_kinds": stop_kinds, "stopped_turns": stopped_turns,
            "completions": completions, "limits": limits_stats, "tool_calls": tool_calls,
            "impact": impact_stats, "retention": retention, "downloads": downloads}


def _usage_token_section(token_rows: dict, display_names: dict) -> dict:
    """トークンの節（合計・provider/model 別・利用者別・日ごと・用途別・利用者×用途別）を作る。"""
    token_model_rows = token_rows["token_model_rows"]
    token_user_rows = token_rows["token_user_rows"]
    token_daily_rows = token_rows["token_daily_rows"]
    usage_event_rows = token_rows["usage_event_rows"]
    usage_event_user_kind_rows = token_rows["usage_event_user_kind_rows"]
    # トークン使用量（provider/model 別・上位ユーザー別・日別）。金額換算はしない。
    token_by_model = [{"provider": r["provider"] or "unknown", "model": r["model"] or "",
                       "turns": r["turns"] or 0, "input": int(r["input"] or 0),
                       "cached_input": int(r["cached_input"] or 0), **vocab._cache_write_fields(r),
                       "output": int(r["output"] or 0),
                       "reasoning_output": int(r["reasoning_output"] or 0)}
                      for r in token_model_rows]
    token_by_user = [{"uid": r["uid"], "display_name": display_names.get(r["uid"]) or r["uid"],
                      "turns": r["turns"] or 0, "input": int(r["input"] or 0),
                      "cached_input": int(r["cached_input"] or 0), **vocab._cache_write_fields(r),
                      "output": int(r["output"] or 0),
                      "reasoning_output": int(r["reasoning_output"] or 0)}
                     for r in token_user_rows]
    token_daily = [{"date": str(r["date"]), "input": int(r["input"] or 0), "output": int(r["output"] or 0)}
                   for r in token_daily_rows]
    # 用途別（kind）内訳。chat 行は token_by_model から合成し、usage_events 由来の行と結合する。usage_events 側の全 NULL 合計はそのまま None（0 に丸めない）。chat 行は elapsed_ms を持たないため elapsed_n=0・total/avg は None。
    token_by_kind = [{"kind": "chat", "provider": m["provider"], "model": m["model"], "calls": m["turns"],
                      "input": m["input"], "cached_input": m["cached_input"],
                      "cache_write": m["cache_write"], "cache_write_unknown": m["cache_write_unknown"],
                      "output": m["output"], "reasoning_output": m["reasoning_output"],
                      "elapsed_ms_total": None, "elapsed_ms_avg": None, "elapsed_n": 0}
                     for m in token_by_model]
    token_by_kind += [{"kind": r["kind"], "provider": r["provider"] or "unknown", "model": r["model"] or "",
                       "calls": int(r["calls"] or 0),
                       "input": int(r["input"]) if r["input"] is not None else None,
                       "cached_input": int(r["cached_input"]) if r["cached_input"] is not None else None,
                       **vocab._cache_write_fields(r),
                       "output": int(r["output"]) if r["output"] is not None else None,
                       "reasoning_output": (int(r["reasoning_output"]) if r["reasoning_output"] is not None
                                            else None),
                       "elapsed_ms_total": (int(r["elapsed_ms_total"]) if r["elapsed_ms_total"] is not None
                                            else None),
                       "elapsed_ms_avg": (float(r["elapsed_ms_avg"]) if r["elapsed_ms_avg"] is not None
                                          else None),
                       "elapsed_n": int(r["elapsed_n"] or 0)}
                      for r in usage_event_rows]
    # ユーザー別×用途別（kind）内訳。chat 行は token_by_user と同じ材料から kind='chat' として合流し、それ以外は usage_event_user_kind_rows 由来（user_id が NULL の行は含まない）。
    token_by_user_kind = [{"uid": r["uid"], "display_name": display_names.get(r["uid"]) or r["uid"],
                          "kind": "chat", "calls": r["turns"] or 0, "input": int(r["input"] or 0),
                          "cached_input": int(r["cached_input"] or 0), **vocab._cache_write_fields(r),
                          "output": int(r["output"] or 0),
                          "reasoning_output": int(r["reasoning_output"] or 0),
                          "elapsed_ms_total": None, "elapsed_ms_avg": None, "elapsed_n": 0}
                         for r in token_user_rows]
    token_by_user_kind += [{"uid": r["uid"], "display_name": display_names.get(r["uid"]) or r["uid"],
                           "kind": r["kind"], "calls": int(r["calls"] or 0),
                           "input": int(r["input"]) if r["input"] is not None else None,
                           "cached_input": int(r["cached_input"]) if r["cached_input"] is not None else None,
                           **vocab._cache_write_fields(r),
                           "output": int(r["output"]) if r["output"] is not None else None,
                           "reasoning_output": (int(r["reasoning_output"]) if r["reasoning_output"] is not None
                                                else None),
                           "elapsed_ms_total": (int(r["elapsed_ms_total"]) if r["elapsed_ms_total"] is not None
                                                else None),
                           "elapsed_ms_avg": (float(r["elapsed_ms_avg"]) if r["elapsed_ms_avg"] is not None
                                              else None),
                           "elapsed_n": int(r["elapsed_n"] or 0)}
                          for r in usage_event_user_kind_rows]
    token_by_user_kind.sort(key=lambda row: (row["uid"], row["kind"]))
    tokens = {
        "totals": {
            "turns": sum(r["turns"] for r in token_by_model),
            "input": sum(r["input"] for r in token_by_model),
            "cached_input": sum(r["cached_input"] for r in token_by_model),
            "cache_write": (sum(r["cache_write"] or 0 for r in token_by_model)
                            if any(r["cache_write"] is not None for r in token_by_model) else None),
            "cache_write_unknown": sum(r["cache_write_unknown"] for r in token_by_model),
            "output": sum(r["output"] for r in token_by_model),
            "reasoning_output": sum(r["reasoning_output"] for r in token_by_model),
        },
        "by_model": token_by_model, "by_user": token_by_user, "daily": token_daily,
        "by_kind": token_by_kind, "by_user_kind": token_by_user_kind,
    }
    return tokens


def usage_stats(days: int = 30, *, time_from: str | None = None, time_to: str | None = None) -> dict:
    """期間内の利用統計を集計する（本文/タイトルは含めない）。
    `time_from`/`time_to`（ISO 8601・オフセット必須）を渡すと `days` の代わりに `[from, to)` を期間に使う（`_usage_period` 参照・規則違反は `UsagePeriodError`）。全クエリは `_usage_period_bounds` の半開区間 `[start_ts, end_exclusive_ts)` で絞る。
    主な項目:
    - users: ターン数（role='user' メッセージ数）降順。totals: 期間合計。daily: 日別ターン数＋日別アクティブユーザー数。period: 集計対象の JST 暦日範囲（日別チャートはこの範囲でゼロ埋め描画する）。
    - lens 内訳・personal 利用ターン数は各 user ターンの最初の assistant 返答だけを数える（`_build_usage_turns`）。
    - トークン（`tokens.*`）は、残っている会話・消した印の会話のターンと、物理削除した会話の合計（`usage_events.kind='chat-deleted'`）を一時表（`_build_usage_tokens`）へ集めて読む。回数は `calls` の合計。
    - ターン由来の集計は、user 発言（`messages`）とその最初の返答の `turn_metrics` 行を一時表（`_build_usage_turns`）へ組み、各集計はそれだけを読む（トークンは activity 優先で失敗ターンの実消費も数える）。`turn_metrics` の無い返答は起動時の補完（`turn_metrics.backfill_missing`）が埋めるまで返答由来の項目に現れない。
    - `c.origin='own'` に限定する（sanitized_snapshot の二重計上を避ける）。`conversations`/`active_days`/`last_active` は role='user' 基準で、`HAVING` により期間内に user turn が 0 件の行を除く。
    - zero_hit／各 user 行の `knowledge_turns`/`zero_hit_turns`/`zero_hit_rate`: lens != 'chat' のターンのうち `turn_metrics.sources_count` が 0 件の割合。
    - heatmap: user メッセージ数を JST 曜日(0=日〜6=土)×時間帯(0-23)で集計（0 件のセルは返さない）。
    - worlds: `conversations.version` 別ターン数。providers: `chat.turn` 監査の `detail->>'provider'` 別ターン数（`_USAGE_KNOWN_PROVIDERS` の allowlist で畳む・stopped ターンも含む）。
    - retention: JST 週（月曜始まり）ごとのアクティブユーザー数の推移と、連続する週ペアをプールした再訪率（週ペアが無ければ `revisit_rate=None`）。
    - downloads: `document.downloaded` 監査の期間合計＋日別内訳（原本DL数）。
    - conversation_turns: 会話あたりの user ターン数の avg/median/max/p90。resume_rate: user ターン数2以上の会話のうち `codex_session_id` が設定された割合（対象会話が無ければ None）。
    - tokens.by_user_kind: ユーザー別×用途別（kind）の calls/tokens/elapsed_ms。chat 行は `token_by_user` から合流し、それ以外は `usage_events`（`user_id IS NOT NULL` のみ）を集計する。user_id が NULL の呼び出しは含まれないため、同一 kind の合計は `by_kind` 以下になりうる。
    - response_time: 全体（`overall`）と経路別（`by_provider`）の `turn_metrics.duration_ms` の avg/median/p90/max/件数（0件なら None・n=0）。確認カードと所要時間が無い行（実行中のターン・停止の終端が無いまま終わったターン）は除く。停止の終端を保存したターンは含む。
    - conversations_top: 期間内に user ターンがある会話について、会話 id・uid・world・user ターン数・用途別内訳（`kinds`）・回答時間の平均を、トークン合計の降順で上位20件（選択は SQL の `_conversations_top_from_sql`・タイトル・本文は含まない）。
    - stop_kinds: `turn_metrics.stop_kind`（`sherpa/stop_kind.py` の閉じた8値）の分布。返答が存在するターン（`message_id IS NOT NULL`）のみで、利用者の明示停止と確認カードは除き、語彙外・NULL は 'unknown' に畳む。
    - completions: `turn_metrics.completion`（complete/partial/stopped/failed）の分布。母集団は stop_kinds と同じ（返答があり確認カードでないターン）で、利用者停止も `stopped` に入る。旧形式の行・語彙外は 'unknown'。
    - tool_calls: 道具の呼び出しの累計（`turn_call_stats`）。道具ごとの回数・見つかった件数の合計・かかった時間の合計・失敗と打ち切りの数（`by_role` に本体・下調べ役・判定不能の内訳）と、記録のあるターン数・記録の欠けの行数。中身（検索語・資料名）は持たない。
    - stopped_turns: 利用者の明示停止（`chat.turn` 監査の `detail.stopped=true`）の件数。境界は `turns`/`stop_kinds` と同じ `turn_created_at`（`_stopped_turns_sql`）。
    期間の基準時刻は指標ごとに違う:
    - ターン由来の集計: user 発言の `turn_created_at`。
    - `usage_events` 由来: イベント自身の `ts`。
    - 巡集計（kind='chat-round'）: その巡が属する user 発言の `created_at`（`_build_usage_rounds`）。
    - 品質採点（`quality_runs`）: 実行期間（`executed_from`/`executed_to`）の完全包含（`depth_quality_stats`）。
    """
    # ① 期間を決める ② 1 本の接続の中で一時表を作りながら行を引く（補助は渡した接続だけを使う）
    # ③ 接続を閉じてから応答の形にする（品質採点はその後に別の接続で引く）
    base._ensure()
    start_ts, end_exclusive_ts, period = base._usage_period(days, time_from=time_from, time_to=time_to)
    with base._connect() as c:
        turn_sql._usage_read_tuning(c)
        turn_sql._build_usage_turns(c, start_ts, end_exclusive_ts, with_next=True)
        activity = _usage_activity_rows(c, start_ts, end_exclusive_ts)
        outcome = _usage_outcome_rows(c, start_ts, end_exclusive_ts)
        token_rows = _usage_token_rows(c, start_ts, end_exclusive_ts)
        conv_rounds = _usage_conversation_round_rows(c, start_ts, end_exclusive_ts)

    display_names = {r["uid"]: r["display_name"] for r in activity["name_rows"]}
    user_section = _usage_user_section(activity, display_names)
    outcome_section = _usage_outcome_section(outcome)
    tokens = _usage_token_section(token_rows, display_names)
    conversations_top = conv_rounds["conversations_top"]
    rounds_stats = conv_rounds["rounds_stats"]

    for conv in conversations_top:
        conv["display_name"] = display_names.get(conv["uid"]) or conv["uid"]

    # 巡別記録（表示専用）の深さ×経路別集計＋理由コードの主張単位分布（巡別＝chat-round の meta 由来／最終＝最終回答の data.claims 由来）。課金集計（tokens.*）とは独立。
    rounds_stats["reason_codes"] = round_sql._round_reason_codes(rounds_stats, conv_rounds["final_reasons"])
    round_sql._merge_final_missing_agg(rounds_stats, conv_rounds["final_missing"])

    return {
        "users": user_section["users"], "totals": user_section["totals"], "daily": user_section["daily"],
        "period": period,
        "zero_hit": user_section["zero_hit"], "worlds": user_section["worlds"],
        "providers": user_section["providers"],
        "heatmap": outcome_section["heatmap"], "retention": outcome_section["retention"],
        "downloads": outcome_section["downloads"], "tokens": tokens,
        "conversation_turns": conv_rounds["conversation_turns"], "resume_rate": conv_rounds["resume_rate"],
        "stop_kinds": outcome_section["stop_kinds"], "stopped_turns": outcome_section["stopped_turns"],
        "completions": outcome_section["completions"],
        "response_time": conv_rounds["response_time"], "limits": outcome_section["limits"],
        "tool_calls": outcome_section["tool_calls"], "impact": outcome_section["impact"],
        "conversations_top": conversations_top,
        "rounds": rounds_stats,
        "quality_runs": quality.depth_quality_stats(days, time_from=time_from, time_to=time_to),
    }
