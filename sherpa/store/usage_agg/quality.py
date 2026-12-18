"""品質採点の集計済みカウントの記録と、条件×巡数別の合算。"""
from __future__ import annotations

import math
from datetime import timedelta

from . import base


# 品質採点の入口。ここは採点結果の集計済みカウントだけを受け取って積む/読む（質問文・回答本文は持たない）。
_QUALITY_COUNT_FIELDS = ("correct", "wrong_assertion", "missing", "regressed", "unrated")

# 採点した条件の閉集合。`main`＝見直しの無い AP、`depth2-*`＝見直しを持つ AP の深さ別（`depth2-quick` が見直し 0 巡・`depth2-standard` は見直し 2 巡）。
QUALITY_RUN_CONDITIONS = ("main", "depth2-quick", "depth2-standard", "depth2-deep", "depth2-max")


def record_depth_quality_run(rounds, counts: dict | None, *, condition: str,
                             executed_from: str, executed_to: str,
                             cost_usd: float | None = None,
                             ts=None, run_id: str | None = None,
                             audit_actor: str | None = None) -> bool:
    """1採点ラン分の集計済みカウントを1行 INSERT する。
    `rounds`: 比較した巡数（0以上）。`counts`: `_QUALITY_COUNT_FIELDS` の一部/全部（欠落キーは0・非負整数以外は0に丸める）。`condition`: `QUALITY_RUN_CONDITIONS` のいずれか（閉集合外は `ValueError`）。`executed_from`/`executed_to`: 質問セットを実行した期間（ISO 8601・オフセット必須・`[from, to)`・集計はこの期間で照会する）。`cost_usd`: 任意（inf/nan・負値・非数値は None へ丸める）。`ts` はテスト用（省略時は DB の `now()`）。
    `run_id`（省略可）: 冪等キー。同じ `run_id` の再送は 2 行目を作らない（None は毎回新規行）。
    `audit_actor`（省略可）: 指定すると、この INSERT と同一トランザクションで監査ログ（`admin.usage_quality_run_recorded`）も書く（監査が失敗すれば INSERT も rollback）。`run_id` 重複でスキップした場合は監査も書かない。
    戻り値: 新規行を作ったら True、`run_id` 重複でスキップしたら False。
    """
    base._ensure()
    if condition not in QUALITY_RUN_CONDITIONS:
        raise ValueError(f"condition は {'/'.join(QUALITY_RUN_CONDITIONS)} のいずれかで指定してください")
    exec_from = base._parse_period_bound(executed_from, "executed_from")
    exec_to = base._parse_period_bound(executed_to, "executed_to")
    if exec_from >= exec_to:
        raise base.UsagePeriodError("executed_from は executed_to より前の日時で指定してください")
    if exec_to - exec_from > timedelta(days=base._USAGE_PERIOD_MAX_DAYS):
        # 照会期間の上限（365日）を超える実行期間は集計に現れないため、登録させない。
        raise base.UsagePeriodError(f"実行期間は最大 {base._USAGE_PERIOD_MAX_DAYS} 日です")
    rounds = int(rounds)
    if rounds < 0:
        raise ValueError("rounds は0以上で指定してください")
    counts = counts if isinstance(counts, dict) else {}
    vals = {}
    for f in _QUALITY_COUNT_FIELDS:
        v = counts.get(f, 0)
        vals[f] = int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else 0
    cost_usd = (float(cost_usd)
                if isinstance(cost_usd, (int, float)) and not isinstance(cost_usd, bool)
                and math.isfinite(cost_usd) and cost_usd >= 0 else None)
    cols = ["rounds", "run_id", "condition", "executed_from", "executed_to",
            "correct", "wrong_assertion", "missing", "regressed", "unrated", "cost_usd"]
    params = [rounds, run_id, condition, exec_from, exec_to,
              vals["correct"], vals["wrong_assertion"], vals["missing"],
              vals["regressed"], vals["unrated"], cost_usd]
    if ts is not None:
        cols.insert(0, "ts")
        params.insert(0, ts)
    placeholders = ",".join(["%s"] * len(cols))
    from sherpa import store as _facade
    with base._connect() as c:
        row = c.execute(
            f"INSERT INTO depth_quality_runs ({','.join(cols)}) VALUES ({placeholders}) "
            "ON CONFLICT (run_id) WHERE run_id IS NOT NULL DO NOTHING RETURNING id",
            params,
        ).fetchone()
        inserted = row is not None
        if inserted and audit_actor is not None:
            _facade._audit_insert(
                c, audit_actor, "admin.usage_quality_run_recorded", "usage", None,
                detail={"rounds": rounds, "condition": condition}, outcome="success", severity="info")
        return inserted


def depth_quality_stats(days: int = 180, *, time_from: str | None = None,
                        time_to: str | None = None) -> dict:
    """`record_depth_quality_run` が積んだ集計済みカウントを条件×巡数別に合算する（既定180日）。
    母集団は実行期間（`executed_from`/`executed_to`）が照会期間に完全に含まれる採点ラン（`from <= executed_from AND executed_to <= to`・登録時刻 `ts` では絞らない）。実行期間を持たない行は入らない。
    """
    base._ensure()
    start_ts, end_exclusive_ts, period = base._usage_period(days, time_from=time_from, time_to=time_to)
    with base._connect() as c:
        rows = c.execute(
            "SELECT condition, rounds, COUNT(*) AS runs, "
            + ", ".join(f"SUM({f}) AS {f}" for f in _QUALITY_COUNT_FIELDS) + ", "
            "  SUM(cost_usd) AS cost_usd_total "
            "FROM depth_quality_runs "
            "WHERE executed_from >= %s AND executed_to <= %s "
            "GROUP BY condition, rounds ORDER BY condition, rounds",
            (start_ts, end_exclusive_ts),
        ).fetchall()
    by_rounds = [
        {"condition": r["condition"], "rounds": r["rounds"], "runs": r["runs"] or 0,
         **{f: int(r[f] or 0) for f in _QUALITY_COUNT_FIELDS},
         "cost_usd_total": float(r["cost_usd_total"]) if r["cost_usd_total"] is not None else None}
        for r in rows
    ]
    return {"period": period, "by_rounds": by_rounds}
