"""一時表 `usage_turns` の組み立てと、それを読むターン単位の集計の SQL。"""
from __future__ import annotations

from . import vocab


# 利用者停止（`chat.turn` 監査の `detail.stopped=true`）を数える SQL。`detail.message_id_user` で `messages` に結合し、その `created_at` を `turns`/`stop_kinds` と同じ `turn_created_at` 境界として使う。`message_id_user` が無い過去行は結合が成立せず `a.created_at`（監査時刻）にフォールバックする。呼び出し側は境界2引数の後に `AND c.user_id = %s` 等を追加できる。
def _stopped_turns_sql() -> str:
    return (
        "SELECT COUNT(*) AS n FROM audit_log a "
        "JOIN conversations c ON a.resource_id = 'conv:' || c.id::text "
        "LEFT JOIN messages um ON um.conversation_id = c.id "
        "  AND um.id = CASE WHEN a.detail->>'message_id_user' ~ '^[0-9]+$' "
        "    THEN (a.detail->>'message_id_user')::bigint END "
        "WHERE a.action='chat.turn' AND a.detail->>'stopped' = 'true' "
        "  AND c.deleted_at IS NULL AND c.origin='own' "
        "  AND COALESCE(um.created_at, a.created_at) >= %s "
        "  AND COALESCE(um.created_at, a.created_at) < %s"
    )


# turn_metrics 版の集計部品（`usage_stats` 専用）。
# 1 ターン＝期間内の user 発言 1 件＋その最初の assistant 返答の `turn_metrics` 行。ターンはリクエストごとに 1 回だけ一時表 `usage_turns` へ組み立て、各集計はこの表だけを読む（回答 JSON には触れない）。
# 対応付けは `turn_metrics.user_message_id` で引き、1 ターンに複数返答があれば `message_id` が最小のもの。`personal_turns` は user 発言の `messages.personal`（`turn_metrics.personal` は回答側の別物）。トークンは `turn_metrics` の値（activity 優先）で、失敗ターンの実消費も数える。
_TURN_LIMIT_FIELDS = vocab._USAGE_LIMIT_INT_FIELDS + vocab._USAGE_LIMIT_BOOL_FIELDS
_TURN_TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens",
                      "cache_write_tokens")


# `usage_turns` から終了理由（`stop_kind.STOP_KINDS` の閉じた語彙）の分布を引く SQL。返答が存在するターン（`message_id IS NOT NULL`）のうち、確認カード（`lens='clarify'`）と利用者停止（`stopped_turns` 側で数える）を除き、語彙外・NULL は 'unknown' へ畳み込む。
_STOP_KINDS_SQL = (
    "SELECT CASE WHEN stop_kind = ANY(%s) THEN stop_kind ELSE 'unknown' END AS stop_kind, COUNT(*) AS n "
    "FROM usage_turns "
    "WHERE message_id IS NOT NULL "
    "  AND lens IS DISTINCT FROM 'clarify' "
    "  AND stop_kind IS DISTINCT FROM 'stopped_by_user' "
    "GROUP BY 1 ORDER BY n DESC"
)


# `usage_turns` から回答の完了状態（`answer_shape.COMPLETIONS`）の分布を引く SQL。母集団は `_STOP_KINDS_SQL` と同じ（返答があり確認カードでないターン）だが、利用者停止も `stopped` として数える。語彙外・NULL（旧形式の行）は 'unknown'。
_COMPLETIONS_SQL = (
    "SELECT CASE WHEN completion = ANY(%s) THEN completion ELSE 'unknown' END AS completion, COUNT(*) AS n "
    "FROM usage_turns "
    "WHERE message_id IS NOT NULL "
    "  AND lens IS DISTINCT FROM 'clarify' "
    "GROUP BY 1 ORDER BY n DESC"
)


_CALL_STATS_SQL = (
    "SELECT s.tool, s.role, SUM(s.calls) AS calls, SUM(s.found) AS found, SUM(s.ms) AS ms, "
    "  SUM(s.errors) AS errors, SUM(s.truncated) AS truncated "
    "FROM turn_call_stats s JOIN usage_turns t ON t.message_id = s.message_id "
    "GROUP BY s.tool, s.role ORDER BY s.tool, s.role"
)
_CALL_META_SQL = (
    "SELECT COUNT(*) AS turns, COALESCE(SUM(tm.call_log_missing), 0) AS missing "
    "FROM usage_turns t JOIN turn_metrics tm ON tm.message_id = t.message_id "
    "WHERE tm.call_log_missing IS NOT NULL"
)
_TOOL_USE_SQL = (
    "SELECT "
    "  COUNT(*) FILTER (WHERE tm.tool_zero_nudged) AS nudged_turns, "
    "  COUNT(*) FILTER (WHERE tm.tool_zero_nudged AND tm.tool_use_verdict = 'used') AS nudged_then_used, "
    "  COUNT(*) FILTER (WHERE tm.notice_kinds ? 'no_tool_use') AS no_tool_use_turns, "
    "  COALESCE(SUM(tm.opened_docs_count), 0) AS opened_docs, "
    "  COUNT(*) FILTER (WHERE tm.opened_docs_count IS NOT NULL AND tm.opened_unknown) AS opened_unknown_turns "
    "FROM usage_turns t JOIN turn_metrics tm ON tm.message_id = t.message_id"
)
_IMPACT_SQL = (
    "SELECT "
    "  COUNT(*) FILTER (WHERE tm.impact_traced) AS traced_turns, "
    "  COUNT(*) FILTER (WHERE tm.impact_traced IS NOT NULL AND NOT tm.impact_traced) AS untraced_turns, "
    "  COALESCE(SUM((tm.impact_counts->>'candidate')::int), 0) AS candidate, "
    "  COALESCE(SUM((tm.impact_counts->>'inspected')::int), 0) AS inspected, "
    "  COALESCE(SUM((tm.impact_counts->>'used')::int), 0) AS used, "
    "  COALESCE(SUM((tm.impact_counts->>'unmapped')::int), 0) AS unmapped, "
    "  COALESCE(SUM((tm.impact_counts->>'more')::int), 0) AS more, "
    "  COALESCE(SUM((tm.impact_counts->>'hidden')::int), 0) AS hidden "
    "FROM usage_turns t JOIN turn_metrics tm ON tm.message_id = t.message_id "
    "WHERE tm.impact_traced IS NOT NULL"
)
_TOOL_USE_FIELDS = ("nudged_turns", "nudged_then_used", "no_tool_use_turns", "opened_docs", "opened_unknown_turns")
_IMPACT_FIELDS = ("traced_turns", "untraced_turns", "candidate", "inspected", "used", "unmapped", "more", "hidden")
_CALL_STAT_FIELDS = ("calls", "found", "ms", "errors", "truncated")


def _tool_calls_stats(rows, meta, tool_use=None) -> dict:
    """道具ごとの累計（`tools`・呼び出しの多い順）と、記録のあるターン数・記録の欠けの行数。各道具に親/下調べ役/判定不能の内訳（`by_role`）を持つ。検索語・資料名は持たない。"""
    tools: dict[str, dict] = {}
    for r in rows:
        t = tools.setdefault(r["tool"], {"tool": r["tool"], **{f: 0 for f in _CALL_STAT_FIELDS}, "by_role": {}})
        vals = {f: int(r[f] or 0) for f in _CALL_STAT_FIELDS}
        for f, v in vals.items():
            t[f] += v
        t["by_role"][r["role"]] = vals
    ordered = sorted(tools.values(), key=lambda t: (-t["calls"], t["tool"]))
    return {"turns": int((meta or {}).get("turns") or 0), "missing": int((meta or {}).get("missing") or 0),
            "tools": ordered, **{f: int((tool_use or {}).get(f) or 0) for f in _TOOL_USE_FIELDS}}


# 共有から続けた会話の、続けた時刻までの写し（`u`＝user 発言・`c`＝その会話）を除く条件。
_NOT_FORK_COPY = "(c.forked_at IS NULL OR u.created_at > c.forked_at)"


def _token_turns_sql(where: str, *, include_unmetered=False) -> str:
    """トークンを持つターンを 1 行ずつ返す SELECT。質問ごとに最初の返答（`_build_usage_turns` と同じ選び方）・`origin='own'`・写しを除く。消した印の会話も含む。
    `where` は `u`（user 発言）・`c`（会話）に掛ける追加の条件。列は `user_id`・`day`（質問の日本時間の日）・`provider`・`model`・トークン 5 種。
    """
    return (
        "SELECT * FROM (SELECT DISTINCT ON (u.id) c.user_id, "
        "  (u.created_at AT TIME ZONE 'Asia/Tokyo')::date AS day, tm.provider, tm.model, "
        + ", ".join(f"tm.{f}" for f in _TURN_TOKEN_FIELDS) + " "
        "FROM messages u JOIN conversations c ON c.id = u.conversation_id "
        "LEFT JOIN turn_metrics tm ON tm.user_message_id = u.id "
        "WHERE u.role = 'user' AND c.origin = 'own' AND " + _NOT_FORK_COPY + " AND " + where + " "
        + ("AND tm.message_id IS NOT NULL " if include_unmetered else "")
        + "ORDER BY u.id, tm.message_id) t"
        + ("" if include_unmetered else " WHERE t.input_tokens IS NOT NULL")
    )


def _deleted_chat_usage_insert_sql() -> str:
    """1 つの会話の利用量を、質問の日（日本時間）・利用者・経路・モデル・キャッシュ書き込みの不明／既知ごとに合計して `usage_events` へ書く INSERT。
    引数は (kind, conversation_id)。`calls`＝ターンの数・`ts`＝その日の正午（日本時間）。会話の番号・資料フォルダ・`meta` は書かない。
    """
    return (
        "INSERT INTO usage_events (ts, kind, provider, model, input_tokens, cached_input_tokens, "
        "  cache_write_tokens, output_tokens, reasoning_output_tokens, calls, user_id) "
        "SELECT (day + time '12:00') AT TIME ZONE 'Asia/Tokyo', %s, COALESCE(provider, ''), model, "
        "  SUM(input_tokens), SUM(cached_input_tokens), SUM(cache_write_tokens), SUM(output_tokens), "
        "  SUM(reasoning_output_tokens), COUNT(*), user_id "
        "FROM (" + _token_turns_sql("u.conversation_id = %s") + ") d "
        "GROUP BY day, user_id, provider, model, (cache_write_tokens IS NULL)"
    )


def _build_usage_tokens(c, start_ts, end_exclusive_ts, *, include_unmetered=False) -> None:
    """トークンの集計の材料（残っている会話と消した印の会話のターン＋`chat-deleted` の行）を一時表 `usage_tokens` へ作る。期間は質問の時刻と `usage_events.ts`。
    ターンは `calls=1`。`cache_write_unknown` は不明の行の `calls`。経路の空文字（`chat-deleted` が NULL の代わりに書く）は NULL に戻す。
    """
    c.execute("DROP TABLE IF EXISTS pg_temp.usage_tokens")
    c.execute(
        "CREATE TEMP TABLE usage_tokens ON COMMIT DROP AS "
        "SELECT user_id, day, provider, model, 1 AS calls, input_tokens AS input, "
        "  cached_input_tokens AS cached_input, cache_write_tokens AS cache_write, "
        "  (cache_write_tokens IS NULL)::int AS cache_write_unknown, output_tokens AS output, "
        "  reasoning_output_tokens AS reasoning_output "
        "FROM (" + _token_turns_sql("u.created_at >= %s AND u.created_at < %s", include_unmetered=include_unmetered) + ") t "
        "UNION ALL "
        "SELECT user_id, (ts AT TIME ZONE 'Asia/Tokyo')::date, NULLIF(provider, ''), model, calls, "
        "  input_tokens, cached_input_tokens, cache_write_tokens, "
        "  CASE WHEN cache_write_tokens IS NULL THEN calls ELSE 0 END, output_tokens, reasoning_output_tokens "
        "FROM usage_events WHERE kind = %s AND ts >= %s AND ts < %s",
        (start_ts, end_exclusive_ts, vocab._DELETED_CHAT_KIND, start_ts, end_exclusive_ts),
    )


def _usage_read_tuning(c) -> None:
    """この集計トランザクションの間だけ（`SET LOCAL`）ソート・ハッシュ集計の作業メモリを広げる（管理者の集計画面専用の短い読み取り）。"""
    c.execute("SET LOCAL work_mem = '64MB'")


def _build_usage_turns(c, start_ts, end_exclusive_ts, *, uid: str | None = None,
                       with_next: bool = False) -> None:
    """期間 `[start_ts, end_exclusive_ts)`（user 発言の created_at 基準）のターンを一時表 `usage_turns` へ作る（呼び出しトランザクションの終了で消える）。`uid` を渡すとその利用者のターンだけ。
    `with_next` は同会話の次の user 発言の時刻（`next_user_created_at`）も持たせ、巡（`_build_usage_rounds`）を所属ターンへ結ぶ区間の終端にする。`turn_jst` は発言時刻の JST 壁時計（日付・曜日・時・週の集計用に 1 回だけ計算する）。
    """
    c.execute("DROP TABLE IF EXISTS pg_temp.usage_turns")
    cols = ", ".join(
        f"tm.{f}" for f in ("message_id", "lens", "provider", "model", "depth_profile", "stop_kind", "completion",
                            "duration_ms", "sources_count", "claims_unknown_reasons",
                            "gate_missing_codes") + _TURN_TOKEN_FIELDS + _TURN_LIMIT_FIELDS)
    if with_next:
        users = ("(SELECT id, conversation_id, created_at, personal, "
                 "    LEAD(created_at) OVER (PARTITION BY conversation_id ORDER BY created_at, id) "
                 "      AS next_user_created_at "
                 "  FROM messages WHERE role = 'user' AND created_at >= %s) u")
        next_col = ", u.next_user_created_at"
        params: list = [start_ts, end_exclusive_ts]
        period_sql = "u.created_at < %s"
    else:
        users = "messages u"
        next_col = ""
        params = [start_ts, end_exclusive_ts]
        period_sql = "u.role = 'user' AND u.created_at >= %s AND u.created_at < %s"
    where_uid = ""
    if uid is not None:
        where_uid = " AND c.user_id = %s"
        params.append(uid)
    c.execute(
        "CREATE TEMP TABLE usage_turns ON COMMIT DROP AS "
        "SELECT DISTINCT ON (u.id) u.id AS user_message_id, u.conversation_id, "
        "  u.created_at AS turn_created_at, (u.created_at AT TIME ZONE 'Asia/Tokyo') AS turn_jst, "
        "  u.personal AS user_personal" + next_col + ", "
        "  c.user_id, c.version, c.codex_session_id, " + cols + " "
        "FROM " + users + " JOIN conversations c ON c.id = u.conversation_id "
        "LEFT JOIN turn_metrics tm ON tm.user_message_id = u.id "
        "WHERE " + period_sql + " AND c.deleted_at IS NULL AND c.origin = 'own' AND " + _NOT_FORK_COPY
        + where_uid + " "
        "ORDER BY u.id, tm.message_id",
        params,
    )


def _turn_token_sum_cols() -> str:
    """`usage_tokens` の合計の列。回数は行の数でなく `calls` の合計。"""
    return ("SUM(calls) AS turns, "
            "SUM(input) AS input, SUM(cached_input) AS cached_input, "
            "SUM(cache_write) AS cache_write, SUM(cache_write_unknown) AS cache_write_unknown, "
            "SUM(output) AS output, SUM(reasoning_output) AS reasoning_output")


def _turn_limits_select_cols() -> str:
    cols = []
    for f in vocab._USAGE_LIMIT_INT_FIELDS:
        cols.append(f"COUNT(*) FILTER (WHERE {f} > 0) AS {f}_turns")
        cols.append(f"COALESCE(SUM({f}), 0) AS {f}_total")
    for f in vocab._USAGE_LIMIT_BOOL_FIELDS:
        cols.append(f"COUNT(*) FILTER (WHERE {f}) AS {f}_turns")
    return ", ".join(cols)
