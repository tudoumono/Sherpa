"""チャット以外の LLM 呼び出し・回答時間・会話単位の集計。"""
from __future__ import annotations

from . import vocab


# 会話の `kinds`（用途別内訳）の並び順: input+output（報告不能=None は 0）の降順・同値は kind 名。バイト予算内へ間引く側は先頭から残すため、重い用途が落ちないようにこの順にする。
def _kind_sort_key(k: dict) -> tuple:
    return (-((k.get("input") or 0) + (k.get("output") or 0)), k.get("kind") or "")


# チャット以外の LLM 呼び出し（`usage_events`）の期間内集計。

# `usage_ev` を（用途 kind・経路・モデル・利用者・会話）で束ねた行から、`keys` 単位の合計を取る列。全 NULL の合計（報告不能のみのグループ）は None のまま保つ（0 に丸めない）。平均所要時間は計測のあった呼び出し（`elapsed_n`）あたり。
_EV_KIND_COLS = (
    "{keys}, SUM(calls) AS calls, SUM(input) AS input, SUM(cached_input) AS cached_input, "
    "SUM(cache_write) AS cache_write, SUM(cache_write_unknown) AS cache_write_unknown, "
    "SUM(output) AS output, SUM(reasoning_output) AS reasoning_output, "
    "SUM(elapsed_ms_total) AS elapsed_ms_total, "
    "SUM(elapsed_ms_total) / NULLIF(SUM(elapsed_n), 0) AS elapsed_ms_avg, "
    "COALESCE(SUM(elapsed_n), 0) AS elapsed_n"
)


def _build_usage_events(c, start_ts, end_exclusive_ts, *, conv_only: bool = False) -> None:
    """期間内の `usage_events`（`chat-round`・`chat-deleted` はチャットと二重に足さないため除く）を、用途 kind・経路・モデル・利用者・会話ごとに束ねて一時表 `usage_ev` へ作る（`usage_events` の走査はここで 1 回だけ）。`conv_only` は `usage_conv`（`_build_usage_conversations`）の会話に属する行だけに絞る。"""
    conv_filter = " AND conversation_id IN (SELECT cid FROM usage_conv)" if conv_only else ""
    c.execute("DROP TABLE IF EXISTS pg_temp.usage_ev")
    c.execute(
        "CREATE TEMP TABLE usage_ev ON COMMIT DROP AS "
        "SELECT user_id, conversation_id, kind, provider, model, SUM(calls) AS calls, "
        "  SUM(input_tokens) AS input, SUM(cached_input_tokens) AS cached_input, "
        "  SUM(cache_write_tokens) AS cache_write, "
        "  COALESCE(SUM(calls) FILTER (WHERE cache_write_tokens IS NULL), 0) AS cache_write_unknown, "
        "  SUM(output_tokens) AS output, SUM(reasoning_output_tokens) AS reasoning_output, "
        "  SUM(elapsed_ms) AS elapsed_ms_total, COUNT(elapsed_ms) AS elapsed_n "
        "FROM usage_events WHERE ts >= %s AND ts < %s AND kind <> 'chat-round' "
        "  AND kind <> '" + vocab._DELETED_CHAT_KIND + "'" + conv_filter + " "
        "GROUP BY user_id, conversation_id, kind, provider, model",
        (start_ts, end_exclusive_ts),
    )


# 回答時間・会話単位の集計（SQL 側で完結し、Python は応答の形へ並べるだけ）。

# 回答時間（ミリ秒）の分布を SQL で求める列。平均は合計/件数、中央値は線形補間（偶数件は中央 2 値の平均）、p90 は最近傍順位（`ceil(0.9 * n)` 番目・補間なし）。
_RESPONSE_TIME_COLS = (
    "COUNT(*) AS n, SUM(d)::float8 / NULLIF(COUNT(*), 0) AS avg, MAX(d) AS max, "
    "percentile_cont(0.5) WITHIN GROUP (ORDER BY d) AS median, "
    "percentile_disc(0.9) WITHIN GROUP (ORDER BY d) AS p90"
)


def _response_time_stats(row) -> dict:
    """`_RESPONSE_TIME_COLS` の行を応答の形へ（0 件なら全て None・n=0）。"""
    n = row["n"] if row else 0
    if not n:
        return {"avg": None, "median": None, "max": None, "p90": None, "n": 0}
    return {"avg": float(row["avg"]), "median": float(row["median"]), "max": int(row["max"]),
            "p90": float(row["p90"]), "n": int(n)}


# 回答時間の母集団: 期間内（回答の created_at）の assistant 返答のうち、他の集計と同じ会話（origin='own'・deleted_at IS NULL・共有から続けた写しを除く）で、確認カードでなく、所要時間が記録された行。
_RESPONSE_TIME_FROM = (
    "FROM turn_metrics tm JOIN messages m ON m.id = tm.message_id "
    "JOIN conversations c ON c.id = tm.conversation_id "
    "WHERE m.created_at >= %s AND m.created_at < %s "
    "  AND c.deleted_at IS NULL AND c.origin = 'own' "
    "  AND (c.forked_at IS NULL OR m.created_at > c.forked_at) "
    "  AND tm.lens IS DISTINCT FROM 'clarify' AND tm.duration_ms IS NOT NULL"
)


def _response_time_from_sql(c, start_ts, end_exclusive_ts) -> dict:
    """`usage_stats().response_time`（全体＋経路別）。"""
    rows = c.execute(
        "SELECT p AS provider, GROUPING(p) AS g, " + _RESPONSE_TIME_COLS + " FROM ("
        "  SELECT COALESCE(NULLIF(tm.provider, ''), 'unknown') AS p, tm.duration_ms AS d "
        + _RESPONSE_TIME_FROM + ") t GROUP BY GROUPING SETS ((), (p))",
        (start_ts, end_exclusive_ts),
    ).fetchall()
    overall = _response_time_stats(next((r for r in rows if r["g"] == 1), None))
    overall["provider"] = None
    by_provider = []
    for r in sorted((r for r in rows if r["g"] == 0), key=lambda r: (-r["n"], r["provider"])):
        row = _response_time_stats(r)
        row["provider"] = r["provider"]
        by_provider.append(row)
    return {"overall": overall, "by_provider": by_provider}


def _build_usage_conversations(c) -> None:
    """`usage_turns` から 1 会話 1 行の一時表 `usage_conv`（会話・利用者・資料フォルダ・期間内の user ターン数・chat のトークン合計・回答時間の平均）を作る。"""
    c.execute("DROP TABLE IF EXISTS pg_temp.usage_conv")
    c.execute(
        "CREATE TEMP TABLE usage_conv ON COMMIT DROP AS "
        "SELECT conversation_id AS cid, user_id AS uid, version AS world, codex_session_id, "
        "  COUNT(*) AS user_turns, "
        "  COUNT(*) FILTER (WHERE input_tokens IS NOT NULL) AS chat_calls, "
        "  SUM(input_tokens) AS chat_input, SUM(cached_input_tokens) AS chat_cached_input, "
        "  SUM(cache_write_tokens) AS chat_cache_write, "
        "  COUNT(*) FILTER (WHERE input_tokens IS NOT NULL AND cache_write_tokens IS NULL) "
        "    AS chat_cache_write_unknown, "
        "  SUM(output_tokens) AS chat_output, SUM(reasoning_output_tokens) AS chat_reasoning_output, "
        "  AVG(duration_ms) FILTER (WHERE lens IS DISTINCT FROM 'clarify') AS avg_response_time_ms "
        "FROM usage_turns GROUP BY conversation_id, user_id, version, codex_session_id"
    )


def _conversation_turn_stats_from_sql(c) -> tuple[dict, float | None]:
    """会話あたりの user ターン数分布（avg/median/max/p90）と resume_rate・session_eligible/recorded（`usage_stats().conversation_turns`/`resume_rate`）。対象は `usage_conv`（期間内に user ターンが 1 件以上ある会話）。user ターン数 2 以上の会話のうち `codex_session_id` が設定された割合が resume_rate（分母 0 なら None）。"""
    r = c.execute(
        "SELECT COUNT(*) AS n, SUM(user_turns)::float8 / NULLIF(COUNT(*), 0) AS avg, MAX(user_turns) AS max, "
        "  percentile_cont(0.5) WITHIN GROUP (ORDER BY user_turns) AS median, "
        "  percentile_disc(0.9) WITHIN GROUP (ORDER BY user_turns) AS p90, "
        "  COUNT(*) FILTER (WHERE user_turns >= 2) AS eligible, "
        "  COUNT(*) FILTER (WHERE user_turns >= 2 AND codex_session_id IS NOT NULL) AS recorded "
        "FROM usage_conv"
    ).fetchone()
    if r["n"]:
        stats = {"avg": float(r["avg"]), "median": float(r["median"]), "max": int(r["max"]),
                 "p90": float(r["p90"])}
    else:
        stats = {"avg": None, "median": None, "max": None, "p90": None}
    eligible, recorded = int(r["eligible"]), int(r["recorded"])
    stats.update(session_eligible=eligible, session_recorded=recorded)
    return stats, ((recorded / eligible) if eligible > 0 else None)


_CONV_TOP_SORT = {
    "tokens": "tok_total", "turns": "cv.user_turns", "elapsed": "el_total"}


def _kind_row(r) -> dict:
    """`usage_events` の kind 別集計行（calls/tokens/elapsed）を応答の形へ。全 NULL の合計は 0 に丸めず None のまま（報告不能と 0 を区別する）。"""
    return {
        "kind": r["kind"], "calls": int(r["calls"] or 0),
        "input": int(r["input"]) if r["input"] is not None else None,
        "cached_input": int(r["cached_input"]) if r["cached_input"] is not None else None,
        **vocab._cache_write_fields(r),
        "output": int(r["output"]) if r["output"] is not None else None,
        "reasoning_output": int(r["reasoning_output"]) if r["reasoning_output"] is not None else None,
        "elapsed_ms_total": int(r["elapsed_ms_total"]) if r["elapsed_ms_total"] is not None else None,
        "elapsed_ms_avg": float(r["elapsed_ms_avg"]) if r["elapsed_ms_avg"] is not None else None,
        "elapsed_n": int(r["elapsed_n"] or 0),
    }


def _conversations_top_from_sql(c, *, sort: str = "tokens", limit: int = 20) -> list[dict]:
    """会話ごとの補助 AI 使用量の上位（`usage_stats().conversations_top`・`usage_conversations`）。
    `usage_conv` を土台に、chat 以外の kind（`usage_ev`）を会話単位で合流し、並び（tokens＝chat と kind の input+output の合算・報告不能は 0 扱い／turns／elapsed）の上位 `limit` 件を SQL で選ぶ（同値は会話 id の昇順）。`usage_events.conversation_id` が NULL の行はどの会話にも合流しない。各会話は `kinds`（chat＋kind 別・input+output の降順）を持つ。
    """
    top = c.execute(
        "SELECT cv.*, COALESCE(cv.chat_input, 0) + COALESCE(cv.chat_output, 0) + COALESCE(ev.tok, 0) AS tok_total, "
        "  COALESCE(ev.el, 0) AS el_total "
        "FROM usage_conv cv LEFT JOIN ("
        "  SELECT conversation_id AS cid, SUM(COALESCE(input, 0) + COALESCE(output, 0)) AS tok, "
        "    SUM(COALESCE(elapsed_ms_total, 0)) AS el FROM usage_ev WHERE conversation_id IS NOT NULL "
        "  GROUP BY conversation_id) ev ON ev.cid = cv.cid "
        "ORDER BY " + _CONV_TOP_SORT[sort] + " DESC, cv.cid LIMIT %s",
        (limit,),
    ).fetchall()
    kind_rows = c.execute(
        "SELECT " + _EV_KIND_COLS.format(keys="conversation_id AS cid, kind") + " "
        "FROM usage_ev WHERE conversation_id = ANY(%s) GROUP BY conversation_id, kind",
        ([r["cid"] for r in top],),
    ).fetchall() if top else []
    kinds_by_cid: dict[int, list[dict]] = {}
    for r in kind_rows:
        kinds_by_cid.setdefault(r["cid"], []).append(_kind_row(r))
    out = []
    for r in top:
        kinds: list[dict] = []
        if (r["chat_calls"] or 0) > 0:
            kinds.append({
                "kind": "chat", "calls": int(r["chat_calls"]),
                "input": int(r["chat_input"] or 0), "cached_input": int(r["chat_cached_input"] or 0),
                **vocab._cache_write_fields({"cache_write": r["chat_cache_write"],
                                       "cache_write_unknown": r["chat_cache_write_unknown"]}),
                "output": int(r["chat_output"] or 0), "reasoning_output": int(r["chat_reasoning_output"] or 0),
                "elapsed_ms_total": None, "elapsed_ms_avg": None, "elapsed_n": 0,
            })
        kinds += kinds_by_cid.get(r["cid"], [])
        kinds.sort(key=_kind_sort_key)
        out.append({
            "conversation_id": r["cid"], "uid": r["uid"], "world": r["world"],
            "user_turns": r["user_turns"] or 0, "kinds": kinds,
            "response_time_avg_ms": (float(r["avg_response_time_ms"])
                                     if r["avg_response_time_ms"] is not None else None),
        })
    return out
