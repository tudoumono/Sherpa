"""回答の同時実行の測定（`scripts/bench/answer_load_check.py`）の、ps の読み取り・区分・集計・SSE・表の組み立て。"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "bench" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


A = _load("answer_load_check")


@pytest.mark.parametrize("text,sec", [("0:01.50", 1.5), ("2:03.25", 123.25), ("01:02:03", 3723.0),
                                      ("1-00:00:10", 86410.0), ("x", 0.0)])
def test_parse_cpu_time(text, sec):
    assert A.parse_cpu_time(text) == pytest.approx(sec)


def test_parse_ps_keeps_command_with_spaces_and_skips_junk():
    out = ("  10     1    10  2048   0:01.00 Mon Dec  7 13:44:37 2026     /usr/bin/python3\n"
           "  11    10    11  1024   0:00.50 Mon Dec  7 13:45:01 2026     /Applications/My App/codex exec\n"
           "garbage line\n")
    rows = A.parse_ps(out)
    assert [r["pid"] for r in rows] == [10, 11]
    assert rows[1]["comm"] == "/Applications/My App/codex exec"
    assert rows[1]["started"] == "Mon Dec 7 13:45:01 2026"
    assert rows[0]["cpu"] == pytest.approx(1.0) and rows[1]["rss_kb"] == 1024


def test_leftover_needs_same_pid_and_start_time():
    seen = {(11, "Mon Dec 7 13:45:01 2026"), (12, "Mon Dec 7 13:45:02 2026")}
    now = A.parse_identities("   11 Mon Dec  7 13:45:01 2026\n   12 Mon Dec  7 14:00:00 2026\nbad\n")
    assert seen & now == {(11, "Mon Dec 7 13:45:01 2026")}


def _row(pid, ppid, pgid, rss=100, cpu=0.0):
    return {"pid": pid, "ppid": ppid, "pgid": pgid, "rss_kb": rss, "cpu": cpu, "comm": ""}


def test_classify_api_worker_window_and_descendants():
    rows = [_row(100, 1, 100), _row(200, 1, 200), _row(300, 1, 300), _row(301, 300, 300),
            _row(110, 100, 110), _row(111, 110, 110), _row(210, 200, 210), _row(999, 1, 999)]
    cats = A.classify(rows, api=100, worker=200, window_pgid=300)
    assert cats == {100: "api", 200: "worker", 300: "window", 301: "window",
                    110: "children", 111: "children", 210: "children"}


def test_classify_without_worker():
    cats = A.classify([_row(100, 1, 100), _row(110, 100, 110)], api=100, worker=None, window_pgid=None)
    assert cats == {100: "api", 110: "children"}


def test_usage_cpu_delta_from_first_sample_and_peaks():
    u = A.Usage()
    cats = {100: "api", 110: "children", 120: "children"}
    u.add([_row(100, 1, 100, 1000, 5.0)], cats)
    u.add([_row(100, 1, 100, 1500, 6.5), _row(110, 100, 110, 300, 0.4), _row(120, 100, 120, 200, 0.1)], cats)
    u.add([_row(100, 1, 100, 1200, 7.0), _row(110, 100, 110, 300, 0.9)], cats)
    s = u.summary()
    assert s["api"] == {"cpu_sec": 2.0, "rss_max_kb": 1500, "procs_max": 1}
    assert s["children"] == {"cpu_sec": 1.0, "rss_max_kb": 500, "procs_max": 2}
    assert s["worker"]["cpu_sec"] == 0.0 and u.samples == 3


def test_percentiles():
    assert A.percentiles([]) == {"n": 0, "p50": None, "p95": None, "max": None}
    p = A.percentiles([float(x) for x in range(1, 21)])
    assert (p["n"], p["p50"], p["p95"], p["max"]) == (20, 11.0, 20.0, 20.0)


def test_sse_payloads_skips_comments():
    lines = ["data: {\"type\":\"node\"}\n", "\n", ": keepalive\n", "\n", "data: {\"type\":\"answer\"}\n", "\n"]
    assert list(A.sse_payloads(lines)) == ['{"type":"node"}', '{"type":"answer"}']


@pytest.mark.parametrize("event,failed", [
    ({"type": "answer", "message": {"answer": {"completion": "complete"}}}, False),
    ({"type": "answer", "message": {"answer": {"agentic_failure": "error"}}}, True),
    ({"type": "answer", "message": {"answer": {"completion": "failed"}}}, True),
    ({"type": "error", "message": "boom"}, True),
    ({"type": "stopped"}, True),
])
def test_turn_failure(event, failed):
    assert (A.turn_failure(event) is not None) is failed


def test_render_table_has_one_row_per_level():
    usage = {c: {"cpu_sec": 1.0, "rss_max_kb": 2048, "procs_max": 1} for c in A.CATEGORIES}
    pct = {"n": 2, "p50": 1.0, "p95": 2.0, "max": 2.0}
    lv = {"concurrency": 2, "done": 2, "failed": 0, "wall_sec": 3.0, "turn_sec": pct, "first_sec": pct,
          "events": pct, "bytes": pct, "usage": usage, "healthz_ms": pct, "healthz_failed": 0,
          "window": {"outputs": 8, "busy": 1, "pool_failed": 0, "other_error": 0}, "window_ms": pct}
    text = A.render_table({"枝のコミット": "x abc"}, [lv])
    assert "- 枝のコミット: x abc" in text
    assert "| 2 | 2 | 0 | 1.00／2.00 |" in text
    assert "| 2 | 1.0／2／1 | 1.0／2／1 | 1.0／2／1 | 1.0／2／1 |" in text
    assert "| 2 | 8 | 1 | 0 | 0 | 1／2／2 |" in text


def test_worker_ready_needs_same_pid_version_and_not_stopping():
    row = {"pid": 42, "state": "idle", "app_version": "1.0+abc"}
    assert A.worker_ready([row], 42, "1.0+abc")
    assert not A.worker_ready([], 42, "1.0+abc")
    assert not A.worker_ready([dict(row, pid=7)], 42, "1.0+abc")
    assert not A.worker_ready([dict(row, app_version="0.9")], 42, "1.0+abc")
    assert not A.worker_ready([dict(row, state="stopping")], 42, "1.0+abc")


def test_guard_child_process_stops_orphan_cleanup(monkeypatch):
    from sherpa import llm, reconcile
    monkeypatch.setattr(reconcile, "reconcile_derivatives", reconcile.reconcile_derivatives)
    monkeypatch.setattr(llm, "assert_openai_base_url_allowed", llm.assert_openai_base_url_allowed)
    A._guard_child_process()
    assert reconcile.reconcile_derivatives is A._no_reconcile
    assert reconcile.reconcile_derivatives() == {"skipped": "answer_load_check", "deleted": []}
    llm.assert_openai_base_url_allowed("http://127.0.0.1:9/v1")
