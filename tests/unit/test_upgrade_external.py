"""移行の道具の `external`（E4）の、DB の要らない部分: `--facts` の記録を受け付ける条件・経路の外し方・決定の対象と決め直し。"""
from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest

from scripts.upgrade_parts import before, cli, common, external
from sherpa.store import external_send as es

NOW = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)


def _review(**kw):
    v = {"state": es.PENDING, "routes": list(es.ROUTES), "facts_applied": False,
         "origin": {"audit_head": "h1", "settings": "fp1"}, "decided_by": None, "decided_at": None, "simple_users": []}
    v.update(kw)
    return es.normalize(v)


def _record(**kw):
    r = {"db_id": "db1", "audit_head": "h1", "settings_fp": "fp1", "stopped": True,
         "live": {"family": "oct", "cli": True, "auth_json": False, "sandbox": True}}
    r.update(kw)
    return r


def test_matching_record_is_accepted():
    assert external.facts_refusals(_record(), _review(), db_id="db1", now=NOW) == []


@pytest.mark.parametrize("change", [
    {"db_id": "db2"},                 # 別の環境の記録
    {"audit_head": "h0"},             # 同じ環境の古い記録・記録の後に 1 問でも使った
    {"settings_fp": "fp0"},           # 記録の後に設定を替えた
    {"stopped": False},               # 動いている間に取った記録
    {"live": {}},                     # 1 回目を取り込んでいない
])
def test_mismatching_record_is_refused(change):
    assert external.facts_refusals(_record(**change), _review(), db_id="db1", now=NOW)


def test_broken_setting_is_refused():
    assert external.facts_refusals(_record(), es.normalize("garbage"), db_id="db1", now=NOW)


def test_narrow_keeps_undetermined_routes():
    ev = {es.ROUTE_SIMPLE: {"applies": False}, es.ROUTE_UNSELECTED: {"applies": True}, es.ROUTE_PERSONAL_ONLY: {"applies": False}}
    assert external.narrow_routes(_review(), ev) == [es.ROUTE_UNSELECTED, es.ROUTE_JOBS]


def _cap(*rows):
    return [{"user_id": u, "agent": a, "codex_model_provider": p} for u, a, p in rows]


def test_first_decision_captures_simple_users_and_changes_only_them():
    review = _review()
    captured = _cap(("u1", "simple", ""), ("u2", "simple", "ollama"))
    new, updates = external.plan_decision(review, captured, {"u1": ["simple", ""], "u2": ["simple", "ollama"]}, external.APPROVE)
    assert updates == [("u1", "", ""), ("u2", "", "")]
    assert new["state"] == es.APPROVED
    assert [e["before"] for e in new["simple_users"]] == [["simple", ""], ["simple", "ollama"]]


def test_second_run_changes_nothing():
    first, _ = external.plan_decision(_review(), _cap(("u1", "simple", "")), {"u1": ["simple", ""]}, external.APPROVE)
    first["decided_at"] = "x"
    again, updates = external.plan_decision(first, [], {"u1": ["", ""]}, external.APPROVE)
    assert updates == []
    assert again["simple_users"] == first["simple_users"]


def test_redecision_uses_the_same_people_and_skips_users_who_changed_later():
    first, _ = external.plan_decision(_review(), _cap(("u1", "simple", ""), ("u2", "simple", "")),
                                      {"u1": ["simple", ""], "u2": ["simple", ""]}, external.APPROVE)
    first["decided_at"] = "x"
    # u2 は本人が Codex（OpenAI）を選び直した。u3 は承認の後に簡易を選んだが、対象は選び直さない
    current = {"u1": ["", ""], "u2": ["codex", "openai"]}
    new, updates = external.plan_decision(first, [], current, external.KEEP_LOCAL)
    assert updates == [("u1", "", "ollama")]
    assert [e["user_id"] for e in new["simple_users"]] == ["u1", "u2"]
    assert new["simple_users"][1]["skipped"] is True
    assert new["state"] == es.LOCAL


def test_local_model_goes_to_ollama_codex_cell_and_keeps_others():
    cat = {"openai": {"chat": {"default": "x"}}, "ollama": {"embed": {"default": "bge-m3"}}}
    out = external.with_local_model(cat, "gpt-oss:20b")
    assert out["ollama"]["codex"] == {"allowed": ["gpt-oss:20b"], "default": "gpt-oss:20b"}
    assert out["ollama"]["embed"] == {"default": "bge-m3"}
    assert out["openai"] == cat["openai"]
    assert "codex" not in cat["ollama"]


def test_live_record_rules():
    live = {"stopped": False, "live": {"cli": True}, "box": "b", "db_id": "d", "settings_fp": "f",
            "created_at": (NOW - timedelta(hours=2)).isoformat()}
    assert before.live_refusals(live, box="b", db_id="d", settings_fp="f", now=NOW) == []
    old = {**live, "created_at": (NOW - timedelta(hours=25)).isoformat()}
    assert before.live_refusals(old, box="b", db_id="d", settings_fp="f", now=NOW)
    assert before.live_refusals(live, box="b", db_id="d", settings_fp="g", now=NOW)
    assert before.live_refusals(live, box="other", db_id="d", settings_fp="f", now=NOW)


def test_auth_counts_if_either_record_says_so():
    assert before.merge_facts({"cli": True, "auth_json": True}, {"auth_json": False})["auth_json"] is True
    assert before.merge_facts({"cli": True, "auth_json": False}, {"auth_json": True})["auth_json"] is True
    merged = before.merge_facts({"cli": None, "auth_json": False}, {"auth_json": False, "sandbox": True})
    assert merged["cli"] is None and merged["auth_json"] is False and merged["sandbox"] is True


@pytest.mark.parametrize("argv", [
    ["external", "--approve-cloud"],
    ["external", "--keep-local", "--by", "admin"],
    ["external", "--approve-cloud", "--keep-local", "--by", "admin"],
])
def test_missing_arguments_exit_2_before_touching_the_db(argv, monkeypatch, tmp_path):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    (tmp_path / "e.env").write_text("COMPOSE_PROJECT_NAME=box-a\n", encoding="utf-8")
    monkeypatch.setattr(common, "connect", lambda **k: pytest.fail("DB につないだ"))
    assert cli.main(["--root", str(tmp_path), "--env", str(tmp_path / "e.env"), *argv]) == common.EXIT_USAGE


def test_after_reads_in_one_snapshot(monkeypatch, tmp_path):
    from psycopg import IsolationLevel

    from scripts.upgrade_parts import commands
    monkeypatch.setattr(os, "environ", os.environ.copy())
    env = tmp_path / "new.env"
    env.write_text("COMPOSE_PROJECT_NAME=new-box\n", encoding="utf-8")
    rec = common.write_record(tmp_path / "r.json", {"kind": common.RECORD_KIND, "version": common.RECORD_VERSION,
                                                     "stopped": True, "baseline": {"tables": {}}, "box": "old-box"})
    seen = {}

    class Conn:
        def __setattr__(self, k, v):
            seen[k] = v

        def __enter__(self):
            raise RuntimeError("stop")

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(common, "connect", lambda **k: Conn())
    with pytest.raises(RuntimeError):
        commands.after(common.Report(), root=tmp_path, env_file=env, record_path=rec)
    assert seen["isolation_level"] == IsolationLevel.REPEATABLE_READ
