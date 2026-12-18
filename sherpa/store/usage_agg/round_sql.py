"""見直しの巡（`usage_rounds`）と最終の主張の集計。"""
from __future__ import annotations

from . import vocab


# 主張の区分キー（`investigation_state.Claim.status`）。SQL 集計はこの3値だけを合算する（usage.py は investigation_state を import しないため値を直接持つ）。
_CLAIM_STATUS_KEYS = ("confirmed", "inferred", "unknown")


# 巡内 limits 増分のキー集合。int 系は合算、bool 系は True の巡数として合算する。
_ROUND_LIMIT_KEYS = vocab._USAGE_LIMIT_INT_FIELDS + vocab._USAGE_LIMIT_BOOL_FIELDS


def _new_round_bucket(depth: str, provider: str) -> dict:
    return {
        "depth_profile": depth, "provider": provider, "rounds": 0,
        "citations_delta_total": 0, "elapsed_ms_total": 0, "elapsed_n": 0,
        "input_tokens": 0, "output_tokens": 0, "tokens_n": 0,
        "claims": {k: 0 for k in _CLAIM_STATUS_KEYS}, "reason_codes": {},
        "limits": {}, "verdicts": {}, "stops": {}, "missing_codes": {},
    }


# `usage_stats()`/`usage_depth_rounds()` が共有する `chat-round` の集計。
# 期間境界は「巡が属する user ターン」の `created_at`（`usage_turns` の境界）を使う。所属ターンは `usage_turns` の区間 `[turn_created_at, next_user_created_at)`（`_build_usage_turns(with_next=True)`）に ts が入るターン。期間内に所属ターンを持たない巡は数えない。
# 所属ターンの返答（`turn_message_id`）はそのターンの最初の返答（`usage_turns.message_id`）。返答が保存されていないターンの巡は `unmatched_rounds` に計上するだけ。
def _build_usage_rounds(c, start_ts) -> None:
    """`usage_turns`（`with_next=True` で構築済み）を前提に、期間内の `chat-round` を 1 回の走査で 2 通りに束ねて一時表 `usage_rounds` へ作る（呼び出しトランザクションの終了で消える）。
    `per_turn=false` の行＝（深さ, 経路, 集計に使う meta の欄）が同じ巡の束（巡数 `w`・所要時間・トークンの合計）。束ねる欄は集計に使う欄だけを生の JSONB のまま取り出す（巡ごとに値の違う欄は束ねる単位に入れない）。
    `per_turn=true` の行＝所属ターン（深さは 1 ターンで一定・経路は最小値）ごとの到達巡数（`max_round`）。型の判定・合算は束ねた後の行に対して行う。
    """
    c.execute("DROP TABLE IF EXISTS pg_temp.usage_rounds")
    c.execute(
        "CREATE TEMP TABLE usage_rounds ON COMMIT DROP AS "
        "SELECT GROUPING(turn_message_id) = 0 AS per_turn, depth, provider, r, cit, cl, lim, ver, stp, mis, "
        "  turn_message_id, "
        "  COUNT(*) AS w, COALESCE(SUM(elapsed_ms), 0) AS elapsed_total, COUNT(elapsed_ms) AS elapsed_n, "
        "  COALESCE(SUM(COALESCE(input_tokens, 0)) FILTER (WHERE input_tokens IS NOT NULL "
        "    OR output_tokens IS NOT NULL), 0) AS input_total, "
        "  COALESCE(SUM(COALESCE(output_tokens, 0)) FILTER (WHERE input_tokens IS NOT NULL "
        "    OR output_tokens IS NOT NULL), 0) AS output_total, "
        "  COUNT(*) FILTER (WHERE input_tokens IS NOT NULL OR output_tokens IS NOT NULL) AS tokens_n, "
        "  MIN(provider COLLATE \"C\") AS turn_provider, "
        "  MAX(CASE WHEN jsonb_typeof(r) = 'number' THEN r::numeric END) AS max_round "
        "FROM ("
        "  SELECT ut.message_id AS turn_message_id, "
        "    COALESCE(NULLIF(ut.depth_profile, ''), 'unknown') AS depth, "
        "    COALESCE(NULLIF(e.provider, ''), 'unknown') AS provider, "
        "    e.input_tokens, e.output_tokens, e.elapsed_ms, "
        "    e.meta->'round' AS r, e.meta->'citations_delta' AS cit, e.meta->'claims' AS cl, "
        "    e.meta->'limits' AS lim, e.meta->'verdict' AS ver, e.meta->'stop' AS stp, "
        "    e.meta->'missing_codes' AS mis "
        "  FROM usage_events e JOIN usage_turns ut ON ut.conversation_id = e.conversation_id "
        "    AND ut.turn_created_at <= e.ts "
        "    AND (ut.next_user_created_at IS NULL OR e.ts < ut.next_user_created_at) "
        "  WHERE e.kind = 'chat-round' AND e.ts >= %s AND e.conversation_id IS NOT NULL"
        ") j GROUP BY GROUPING SETS ((depth, provider, r, cit, cl, lim, ver, stp, mis), "
        "(turn_message_id, depth))",
        (start_ts,),
    )


# 束ねた巡（`per_turn=false`）の欄を型付きにする。型が合わない値は NULL（数えない）。
_ROUND_GROUPS_CTE = (
    "WITH g AS ("
    "  SELECT depth, provider, w, elapsed_total, elapsed_n, input_total, output_total, tokens_n, "
    "    CASE WHEN jsonb_typeof(r) = 'number' THEN r::numeric END AS rnd, "
    "    CASE WHEN jsonb_typeof(cit) = 'number' THEN cit::numeric END AS cit, "
    "    CASE WHEN jsonb_typeof(cl->'confirmed') = 'number' THEN (cl->'confirmed')::numeric END AS cl_confirmed, "
    "    CASE WHEN jsonb_typeof(cl->'inferred') = 'number' THEN (cl->'inferred')::numeric END AS cl_inferred, "
    "    CASE WHEN jsonb_typeof(cl->'unknown') = 'number' THEN (cl->'unknown')::numeric END AS cl_unknown, "
    "    CASE WHEN jsonb_typeof(cl->'reason_codes') = 'object' THEN cl->'reason_codes' END AS reason_codes, "
    "    CASE WHEN jsonb_typeof(lim) = 'object' THEN lim END AS limits, "
    "    CASE WHEN jsonb_typeof(ver) = 'string' THEN ver #>> '{}' END AS verdict, "
    "    CASE WHEN jsonb_typeof(stp) = 'string' THEN stp #>> '{}' END AS stop, "
    "    CASE WHEN jsonb_typeof(mis) = 'array' THEN mis END AS missing "
    "  FROM usage_rounds WHERE NOT per_turn"
    ") "
)


def _dec(v):
    """SQL の合計（numeric）を JSON 向けの数へ（整数値なら int・小数なら float）。"""
    if v is None:
        return 0
    return int(v) if v == v.to_integral_value() else float(v)


def _round_fine_buckets(scalars, reasons, limits, labels) -> dict[tuple, dict]:
    """深さ×経路×巡番号ごとの群を、問い合わせの行から足し上げる（scalars → reasons → limits → labels の順に足す）。"""
    by_fine: dict[tuple, dict] = {}

    def _bucket(r) -> dict:
        rd = r["rnd"]
        round_no = int(rd) if rd is not None else None
        key = (r["depth"], r["provider"], round_no)
        agg = by_fine.get(key)
        if agg is None:
            agg = by_fine[key] = _new_round_bucket(r["depth"], r["provider"])
            agg["round_no"] = round_no
        return agg

    for r in scalars:
        agg = _bucket(r)
        agg["rounds"] += int(r["rounds"])
        agg["citations_delta_total"] += _dec(r["cit"])
        agg["elapsed_ms_total"] += int(r["elapsed_total"])
        agg["elapsed_n"] += int(r["elapsed_n"])
        agg["input_tokens"] += int(r["input_total"])
        agg["output_tokens"] += int(r["output_total"])
        agg["tokens_n"] += int(r["tokens_n"])
        for status in _CLAIM_STATUS_KEYS:
            agg["claims"][status] += int(r[f"cl_{status}"] or 0)
    for r in reasons:
        agg = _bucket(r)
        agg["reason_codes"][r["code"]] = agg["reason_codes"].get(r["code"], 0) + int(r["n"])
    for r in limits:
        agg = _bucket(r)
        agg["limits"][r["lim"]] = agg["limits"].get(r["lim"], 0) + _dec(r["n"])
    for r in labels:
        agg = _bucket(r)
        agg[r["f"]][r["v"]] = agg[r["f"]].get(r["v"], 0) + int(r["n"])
    return by_fine


def _round_depth_provider_totals(by_fine: dict[tuple, dict]) -> dict[tuple, dict]:
    """深さ×経路の合計を、巡番号別の群を入れた順に足し上げる。"""
    by_dp: dict[tuple, dict] = {}
    for (depth, provider, _rn), a in by_fine.items():
        t = by_dp.setdefault((depth, provider), _new_round_bucket(depth, provider))
        for f in ("rounds", "citations_delta_total", "elapsed_ms_total", "elapsed_n",
                  "input_tokens", "output_tokens", "tokens_n"):
            t[f] += a[f]
        for status in _CLAIM_STATUS_KEYS:
            t["claims"][status] += a["claims"][status]
        for f in ("reason_codes", "limits", "verdicts", "stops", "missing_codes"):
            for k, n in a[f].items():
                t[f][k] = t[f].get(k, 0) + n
    return by_dp


def _finalize_round(agg: dict) -> dict:
    """群に所要時間と引用の増分の平均を足した写しを返す。"""
    return {**agg,
            "elapsed_ms_avg": (agg["elapsed_ms_total"] / agg["elapsed_n"]) if agg["elapsed_n"] else None,
            "citations_delta_avg": (agg["citations_delta_total"] / agg["rounds"]) if agg["rounds"] else None}


def _round_stats_from_sql(c) -> dict:
    """一時表 `usage_rounds`（`_build_usage_rounds`）を SQL で集計し、`_compute_round_stats` と同じ形の dict を返す。
    深さ×経路×巡番号ごとの合計・理由コード/limits/verdict/stop/不足軸の分類別合計・到達巡数の分布をすべて SQL が返し、Python は応答の形へ並べるだけ。型の規則は `_accumulate_round` と同じ。保存済みの `chat-round` の `meta` は書込側の型どおりであることを前提にする（欠落・NULL は数えない）。
    """
    scalars = c.execute(
        _ROUND_GROUPS_CTE +
        "SELECT depth, provider, rnd, SUM(w) AS rounds, SUM(w * cit) AS cit, SUM(elapsed_total) AS elapsed_total, "
        "  SUM(elapsed_n) AS elapsed_n, SUM(input_total) AS input_total, SUM(output_total) AS output_total, "
        "  SUM(tokens_n) AS tokens_n, SUM(w * cl_confirmed) AS cl_confirmed, "
        "  SUM(w * cl_inferred) AS cl_inferred, SUM(w * cl_unknown) AS cl_unknown "
        "FROM g GROUP BY depth, provider, rnd"
    ).fetchall()
    reasons = c.execute(
        _ROUND_GROUPS_CTE +
        "SELECT g.depth, g.provider, g.rnd, k.key AS code, SUM(g.w * (k.value)::numeric) AS n "
        "FROM g CROSS JOIN LATERAL jsonb_each(g.reason_codes) k "
        "WHERE jsonb_typeof(k.value) = 'number' GROUP BY g.depth, g.provider, g.rnd, k.key"
    ).fetchall()
    limits = c.execute(
        _ROUND_GROUPS_CTE +
        "SELECT g.depth, g.provider, g.rnd, k.key AS lim, "
        "  SUM(g.w * CASE WHEN jsonb_typeof(k.value) = 'boolean' THEN 1 ELSE (k.value)::numeric END) AS n "
        "FROM g CROSS JOIN LATERAL jsonb_each(g.limits) k "
        "WHERE k.key = ANY(%s) AND ((jsonb_typeof(k.value) = 'boolean' AND k.value = 'true'::jsonb) "
        "  OR jsonb_typeof(k.value) = 'number') "
        "GROUP BY g.depth, g.provider, g.rnd, k.key",
        (list(_ROUND_LIMIT_KEYS),),
    ).fetchall()
    labels = c.execute(
        _ROUND_GROUPS_CTE +
        "SELECT depth, provider, rnd, 'verdicts' AS f, verdict AS v, SUM(w) AS n FROM g "
        "WHERE verdict <> '' GROUP BY depth, provider, rnd, verdict "
        "UNION ALL "
        "SELECT depth, provider, rnd, 'stops', stop, SUM(w) FROM g "
        "WHERE stop <> '' GROUP BY depth, provider, rnd, stop "
        "UNION ALL "
        "SELECT g.depth, g.provider, g.rnd, 'missing_codes', e.code #>> '{}', SUM(g.w) "
        "FROM g CROSS JOIN LATERAL jsonb_array_elements(g.missing) e(code) "
        "WHERE jsonb_typeof(e.code) = 'string' AND (e.code #>> '{}') <> '' "
        "GROUP BY g.depth, g.provider, g.rnd, e.code #>> '{}'"
    ).fetchall()
    dist = c.execute(
        "SELECT depth, turn_provider AS provider, "
        "  CASE WHEN COALESCE(max_round, 0) > 0 THEN max_round ELSE 1 END AS rounds_reached, "
        "  COUNT(*) AS turns "
        "FROM usage_rounds WHERE per_turn AND turn_message_id IS NOT NULL "
        "GROUP BY 1, 2, 3"
    ).fetchall()
    unmatched = c.execute(
        "SELECT COALESCE(SUM(w), 0) AS n FROM usage_rounds WHERE per_turn AND turn_message_id IS NULL"
    ).fetchone()["n"]

    by_fine = _round_fine_buckets(scalars, reasons, limits, labels)
    by_dp = _round_depth_provider_totals(by_fine)

    return {
        "by_depth_provider": [
            _finalize_round(a) for a in sorted(by_dp.values(), key=lambda a: (a["depth_profile"], a["provider"]))],
        "by_round": [
            _finalize_round(a) for a in sorted(
                by_fine.values(),
                key=lambda a: (a["depth_profile"], a["provider"], a["round_no"] is None, a["round_no"] or 0))],
        "round_distribution": [
            {"depth_profile": r["depth"], "provider": r["provider"],
             "rounds_reached": int(r["rounds_reached"]), "turns": r["turns"]}
            for r in sorted(dist, key=lambda r: (r["depth"], r["provider"], int(r["rounds_reached"])))],
        "unmatched_rounds": int(unmatched),
    }


# 最終回答の不明理由コード（`turn_metrics.claims_unknown_reasons`）と最終ゲートの不足軸（`gate_missing_codes`）を、組み立て済みの一時表 `usage_turns` から取る（`usage_stats()`/`usage_depth_rounds()` が共有）。主張を持つターン（`claims_unknown_reasons` が NULL でない）だけが対象。
# `gate_missing_codes`（Codex 経路の最終ゲート）は `chat-round` を発生させないため、ここが唯一の取得点（API 経路は NULL のまま＝二重計上にならない）。深さ×経路×コードの合計だけを SQL が返す（規則は `_compute_final_reason_codes`/`_compute_final_missing_codes` と同一）。
def _final_claims_from_sql(c) -> tuple[list[dict], dict[tuple, dict[str, int]]]:
    """`(最終回答の不明理由コード分布, 最終ゲートの不足軸の深さ×経路別合算)`。"""
    # 同じ値のターンを先に 1 回の走査で束ね（ターン数 `w`）、束ねた行だけを展開して `w` 倍で足す。
    c.execute("DROP TABLE IF EXISTS pg_temp.usage_claims")
    c.execute(
        "CREATE TEMP TABLE usage_claims ON COMMIT DROP AS "
        "SELECT COALESCE(NULLIF(depth_profile, ''), 'unknown') AS depth, "
        "  COALESCE(NULLIF(provider, ''), 'unknown') AS provider, "
        "  claims_unknown_reasons AS reasons, gate_missing_codes AS gate, COUNT(*) AS w "
        "FROM usage_turns WHERE claims_unknown_reasons IS NOT NULL GROUP BY 1, 2, 3, 4"
    )
    reason_rows = c.execute(
        "SELECT g.depth, g.provider, k.key AS code, SUM(g.w * (k.value)::numeric) AS n "
        "FROM usage_claims g CROSS JOIN LATERAL jsonb_each(g.reasons) k "
        "WHERE jsonb_typeof(g.reasons) = 'object' AND jsonb_typeof(k.value) = 'number' "
        "GROUP BY 1, 2, 3"
    ).fetchall()
    # 空のオブジェクト（最終ゲートはあるが不足軸が無い）も「その深さ×経路のバケットが在る」印として返す（k.key が NULL の行）。
    gate_rows = c.execute(
        "SELECT g.depth, g.provider, k.key AS code, "
        "  SUM(CASE WHEN jsonb_typeof(k.value) = 'number' THEN g.w * (k.value)::numeric ELSE 0 END) AS n "
        "FROM usage_claims g LEFT JOIN LATERAL jsonb_each(g.gate) k ON true "
        "WHERE jsonb_typeof(g.gate) = 'object' GROUP BY 1, 2, 3"
    ).fetchall()
    reasons: dict[tuple, dict[str, int]] = {}
    for r in reason_rows:
        reasons.setdefault((r["depth"], r["provider"]), {})[r["code"]] = int(r["n"])
    missing_agg: dict[tuple, dict[str, int]] = {}
    for r in gate_rows:
        bucket = missing_agg.setdefault((r["depth"], r["provider"]), {})
        if r["code"] is not None:
            bucket[r["code"]] = bucket.get(r["code"], 0) + int(r["n"])
    final_reasons = [
        {"depth_profile": dp, "provider": pv, "reason_code": code, "claims": n}
        for (dp, pv), bucket in sorted(reasons.items())
        for code, n in sorted(bucket.items())
    ]
    return final_reasons, missing_agg


def _merge_final_missing_agg(rounds_stats: dict, agg: dict[tuple, dict[str, int]]) -> None:
    if not agg:
        return
    by_key = {(a["depth_profile"], a["provider"]): a for a in rounds_stats["by_depth_provider"]}
    for key, codes in agg.items():
        bucket = by_key.get(key)
        if bucket is None:
            bucket = _new_round_bucket(*key)
            bucket["elapsed_ms_avg"] = None
            bucket["citations_delta_avg"] = None
            by_key[key] = bucket
            rounds_stats["by_depth_provider"].append(bucket)
        for code, n in codes.items():
            bucket["missing_codes"][code] = bucket["missing_codes"].get(code, 0) + n
    rounds_stats["by_depth_provider"].sort(key=lambda a: (a["depth_profile"], a["provider"]))


def _round_reason_codes(rounds_stats: dict, final_reasons: list[dict]) -> dict:
    """理由コード分布の2軸（`final`＝最終回答の主張／`rounds`＝巡別記録の主張内訳の合算）。"""
    return {
        "final": final_reasons,
        "rounds": [
            {"depth_profile": a["depth_profile"], "provider": a["provider"],
             "reason_code": code, "claims": n}
            for a in rounds_stats["by_depth_provider"]
            for code, n in sorted(a["reason_codes"].items())
        ],
    }
