"""利用統計（`sherpa.store.usage_agg`）の戻り値の全体の回帰試験（集計を部品へ分ける前後で、利用者に見える数字と並びが変わらないことの網）。

使われていない過去の週に仕込み（`tests/_usage_seed.py`）、入口ごとの戻り値を比べる形にして期待値（`tests/api/goldens/usage/`）と突き合わせる。
期待値の作り直しは `scripts/golden/usage_golden.py --write`、違いの中身は `scripts/golden/usage_golden.py --diff <git-ref>` で見る。

要 Postgres。DB 不可は SKIP。
"""
from __future__ import annotations

import pytest

import _usage_seed as S
from _common import _try_init


@pytest.fixture(scope="module")
def seeded():
    _try_init()
    s = S.seed()
    try:
        yield s
    finally:
        S.cleanup(s)


def test_every_case_has_a_golden():
    have = sorted(p.stem for p in S.GOLDEN_DIR.glob("*.json"))
    assert have == sorted(S.CASES), "期待値とケースが合わない（scripts/golden/usage_golden.py --write）"


@pytest.mark.parametrize("case", S.CASES)
def test_usage_case_matches_golden(seeded, case):
    got = S.snapshot(case, seeded)
    expected = S.read_golden(case)
    if not S.same(got, expected):
        pytest.fail(f"{case}: 戻り値が期待値と違う（scripts/golden/usage_golden.py --diff HEAD --case {case} で中身を見る）\n"
                    + "\n".join(S.diff_rows(expected, got, case)))


def _nonzero(stats: dict) -> dict[str, bool]:
    tc, impact, users = stats["tool_calls"], stats["impact"], stats["users"]
    roles = {role for tool in tc["tools"] for role in tool["by_role"]}
    kinds = stats["tokens"]["by_kind"]
    return {
        "completions": len(stats["completions"]) == 4 and all(c["turns"] for c in stats["completions"]),
        "tool_calls.tools.by_role": roles == {"parent", "child", "undetermined"},
        **{f"tool_calls.{f}": tc[f] > 0 for f in ("turns", "missing", "no_tool_use_turns", "opened_unknown_turns",
                                                   "nudged_turns", "nudged_then_used", "opened_docs")},
        **{f"impact.{f}": v > 0 for f, v in impact.items()},
        "quality_runs": len(stats["quality_runs"]["by_rounds"]) >= 2,
        "users.active_days": all(u["active_days"] for u in users) and max(u["active_days"] for u in users) > 1,
        "users.worlds": all(u["worlds"] for u in users),
        "users.last_active": all(u["last_active"] for u in users),
        "users.display_name": sum(u["display_name"] == u["uid"] for u in users) == 1,
        "worlds": len(stats["worlds"]) == 2,
        "stop_kinds": {"completed", "timeout", "unknown"} <= {r["stop_kind"] for r in stats["stop_kinds"]},
        "stopped_turns": stats["stopped_turns"] > 0,
        "providers": {"codex", "openai", "unknown"} <= {r["provider"] for r in stats["providers"]},
        "heatmap": len(stats["heatmap"]) > 3,
        "limits": {"codex", "openai", "unknown"} <= {r["provider"] for r in stats["limits"]["by_provider"]},
        "by_kind": {"chat", "chat-sub", "chat-review", "vlm", "embed"} <= {r["kind"] for r in kinds},
        "cache_write.none_and_zero": any(r["cache_write"] is None for r in kinds)
        and any(r["cache_write"] == 0 for r in kinds) and stats["tokens"]["totals"]["cache_write_unknown"] > 0,
        "rounds.unmatched": stats["rounds"]["unmatched_rounds"] > 0,
        "rounds.reason_codes": all(stats["rounds"]["reason_codes"].values()),
        "rounds.missing_codes": any(r["missing_codes"] for r in stats["rounds"]["by_depth_provider"]),
        "downloads": stats["downloads"]["total"] > 0,
        "resume_rate": stats["resume_rate"] is not None,
        "conversations_top": len(stats["conversations_top"]) >= 5,
    }


def test_seed_fills_every_watched_field():
    """仕込みが、今ある試験で値まで確かめていない欄をどれも 0 でなくしている（固定が空振りしない）。"""
    stats = S.read_golden("stats_week")
    assert [name for name, ok in _nonzero(stats).items() if not ok] == []
    two = S.read_golden("stats_two_weeks")
    assert two["retention"]["revisit_rate"] is not None and len(two["retention"]["weekly"]) == 2
    empty = S.read_golden("stats_empty_week")
    assert empty["users"] == [] and empty["totals"]["turns"] == 0


def test_lists_ordered_by_count_have_no_equal_counts():
    """件数の降順だけで並ぶ一覧に同じ件数が無い（並びが SQL の都合で揺れず、並びそのものを固定できる）。"""
    for case in ("stats_week", "stats_two_weeks"):
        stats = S.read_golden(case)
        for name, rows in (("stop_kinds", stats["stop_kinds"]), ("completions", stats["completions"]),
                           ("providers", stats["providers"])):
            counts = [r["turns"] for r in rows]
            assert len(counts) == len(set(counts)), (case, name, counts)
        by_model = [(r["input"], r["output"]) for r in stats["tokens"]["by_model"]]
        assert len(by_model) == len(set(by_model)), (case, by_model)
        by_kind: dict[str, list] = {}
        for r in stats["tokens"]["by_kind"]:
            if r["kind"] != "chat":
                by_kind.setdefault(r["kind"], []).append(r["input"])
        assert all(len(v) == len(set(v)) for v in by_kind.values()), (case, by_kind)


def test_another_week_gives_the_same_stats(seeded):
    """監査の行が残っていても、次の仕込みは別の週を選び、同じ戻り値になる。"""
    again = S.seed()
    try:
        assert again.base != seeded.base
        got = S.snapshot("stats_week", again)
        expected = S.read_golden("stats_week")
        assert S.same(got, expected), "\n".join(S.diff_rows(expected, got, "stats_week"))
    finally:
        S.cleanup(again)


def test_seeded_audit_rows_keep_the_hash_chain(seeded):
    """仕込んだ監査の行は、作成時刻を指定しても本体と同じ手順で書かれている（行のハッシュと直前の行とのつながりが合う）。"""
    from sherpa import store
    fields = store._AUDIT_CANON_FIELDS
    with store._connect() as c:
        rows = c.execute("SELECT id, prev_hash, entry_hash, " + ", ".join(fields) + " FROM audit_log "
                         "WHERE actor_user_id = ANY(%s) ORDER BY id", (seeded.uids,)).fetchall()
        assert len(rows) == 15
        assert all(seeded.base - S._at(hours=1) <= r["created_at"] < seeded.base + S._at(7) for r in rows)
        for r in rows:
            assert r["entry_hash"] == store._audit_entry_hash(r["prev_hash"], {k: r[k] for k in fields}), r["id"]
            prev = c.execute("SELECT entry_hash FROM audit_log WHERE id < %s AND entry_hash IS NOT NULL "
                             "ORDER BY id DESC LIMIT 1", (r["id"],)).fetchone()
            assert r["prev_hash"] == (prev["entry_hash"] if prev else None), r["id"]
