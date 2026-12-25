"""取り込みの測定の OCR の部分（`scripts/bench/ingest_load_check.py --ocr`・`scripts/bench/ingest_load_ocr.py`・`scripts/bench/ingest_load_probe.py`・
`scripts/bench/es_clone_probe.py`）と、資料の生成の OCR の語（`scripts/bench/gen_office_corpus.py --ocr-mark`）の、ストア・docker なしで確かめられる部分。"""
from __future__ import annotations

import importlib.util
import pathlib
import subprocess
import sys
import types
import urllib.error
import zipfile

import pytest

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _load(name: str, sub: str = "scripts/bench"):
    spec = importlib.util.spec_from_file_location(name, ROOT / sub / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_load("answer_load_check")
P = _load("ingest_load_probe")
O = _load("ingest_load_ocr")
C = _load("ingest_load_check")
E = _load("es_clone_probe")
G = _load("gen_office_corpus", "scripts/bench")


def _parts(path: pathlib.Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as z:
        return {n: z.read(n) for n in z.namelist()}


@pytest.mark.parametrize("kind,idx", [("docx", 4), ("xlsx", 2), ("pptx", 2)])
def test_office_ocr_mark_is_only_in_the_pictures(tmp_path, kind, idx):
    plain, marked, again = tmp_path / f"p.{kind}", tmp_path / f"m.{kind}", tmp_path / f"a.{kind}"
    assert G.build_file(kind, idx, 7, plain) == 0
    stamped = G.build_file(kind, idx, 7, marked, ocr_mark=True)
    assert stamped > 0 and G.build_file(kind, idx, 7, again, ocr_mark=True) == stamped
    assert marked.read_bytes() == again.read_bytes()
    a, b = _parts(plain), _parts(marked)
    assert a.keys() == b.keys()
    media = {n for n in a if "/media/" in n}
    assert len(media) == stamped and all(a[n] != b[n] for n in media)
    assert all(a[n] == b[n] for n in a if n not in media)
    assert all(G.OCR_MARK.encode() not in v and G.OCR_MARK.lower().encode() not in v for v in b.values())


def test_image_and_scan_pdf_ocr_mark_has_no_text_layer(tmp_path):
    import pypdfium2
    for kind, name in (("png", "i.png"), ("jpg", "i.jpg"), ("pdf_scan", "s.pdf")):
        plain, marked = tmp_path / f"p-{name}", tmp_path / f"m-{name}"
        G.build_file(kind, 3, 7, plain)
        stamped = G.build_file(kind, 3, 7, marked, ocr_mark=True)
        assert stamped >= 1 and plain.read_bytes() != marked.read_bytes()
        assert G.OCR_MARK.encode() not in marked.read_bytes()
    doc = pypdfium2.PdfDocument(str(tmp_path / "m-s.pdf"))
    assert all(G.OCR_MARK not in page.get_textpage().get_text_range() for page in doc)
    assert G.build_file("pdf", 3, 7, tmp_path / "t.pdf", ocr_mark=True) == 0


def test_ocr_summary_counts_files_with_marked_images():
    made = [(("a.docx", "docx", 0, 1, "h"), 3), (("b.docx", "docx", 1, 1, "h"), 0), (("c.png", "png", 0, 1, "h"), 1),
            (("d.pdf", "pdf_scan", 0, 1, "h"), 2)]
    assert G.ocr_summary(made) == {"ocr_mark": G.OCR_MARK, "ocr_expected": 3, "ocr_files": {"docx": 1, "pdf_scan": 1, "png": 1},
                                   "ocr_images": 6, "ocr_images_by_file": {"a.docx": 3, "c.png": 1, "d.pdf": 2}}


def _hits(*pairs):
    return [("full", t, "search_hits.ocr", v) for t, v in pairs] + [("diff", 1.0, "search_hits.ocr", 99)]


def test_ocr_times_settled_uses_final_count_as_target():
    series = _hits((1.0, 0), (5.0, 2), (9.0, 7), (14.0, 8), (20.0, 8))
    out = P.ocr_times(series, "full", 6.0, 10, "settled")
    assert out["hits_at_t_first"] == 2 and out["final_hits"] == 8 and out["target"] == 8
    assert out["t_all_sec"] == 14.0 and out["unread"] == 2 and out["ended_by"] == "settled"


def test_ocr_times_timeout_needs_the_expected_count():
    series = _hits((1.0, 0), (5.0, 4))
    out = P.ocr_times(series, "full", 0.5, 10, "timeout")
    assert out["hits_at_t_first"] == 0 and out["target"] == 10 and out["t_all_sec"] is None and out["unread"] == 6
    assert P.ocr_times([], "full", None, 3, "settled")["t_all_sec"] is None


def test_last_change_idle_and_dist():
    series = _hits((1.0, 0), (2.0, 0), (3.0, 5), (4.0, 5))
    assert P.last_change(series, "full", "search_hits.ocr") == 3.0
    assert P.last_change(series, "full", "other") is None
    busy = dict.fromkeys(P.OCR_BUSY, 0)
    assert P.ocr_idle(busy) and not P.ocr_idle(None) and not P.ocr_idle({**busy, "awaiting_publication": 1})
    assert P.dist([5, 1, 3, None, 2, 4]) == {"n": 5, "median": 3, "p90": 5, "max": 5}
    assert P.dist([]) == {"n": 0}


def _log(t: str, msg: str) -> str:
    return f"2026-12-12 10:00:{t} INFO sherpa.ingest.convert: 取り込みの進み具合: {msg}"


def test_parse_substages_pairs_start_and_end_inside_the_window():
    from datetime import datetime
    base = datetime(2026, 12, 12, 10, 0, 0).timestamp()
    lines = [_log("00,000", "ソースを解析しています を始めます（全 3 件）"),
             _log("01,500", "ソースを解析しています 2/3 件（66%・経過 1 秒）"),
             _log("02,000", "ソースを解析しています が終わりました（3 件・2 秒）"),
             _log("03,000", "全文索引を確定し、付け替えています を始めます"),
             _log("03,250", "全文索引を確定し、付け替えています が終わりました（0 件・0 秒）"),
             _log("04,000", "全文索引を確定し、付け替えています を始めます"),
             _log("04,500", "全文索引を確定し、付け替えています が途中で止まりました（0 件・0 秒）"),
             _log("50,000", "埋め込みを取っています を始めます（全 9 件）"),
             _log("51,000", "埋め込みを取っています が終わりました（9 件・1 秒）"), "壊れた行"]
    got = P.parse_substages(lines, base - 1, base + 10)
    assert got == {"ソースを解析しています": {"sec": 2.0, "n": 1}, "全文索引を確定し、付け替えています": {"sec": 0.75, "n": 2}}
    table = P.substage_table({**got, "知らない段": {"sec": 1.0, "n": 1}}, {"office_md": 4.5})
    assert table["wanted"]["convert"] == 4.5 and table["wanted"]["graph_defs"] == 2.0 and table["wanted"]["es_swap"] == 0.75
    assert table["wanted"]["es_bulk"] is None and "bulk" in table["missing"] and "変換" not in table["missing"]
    assert table["others"] == {"知らない段": {"sec": 1.0, "n": 1}}


def _scenario(**extra) -> dict:
    return {"scenario": "full", "status": "auto_published", "times": {}, "search": {}, "stages": {}, "stages_order": [],
            "memory": {"worker_tree_max_kb": 0, "children_max_kb": 0, "api_max_kb": 0, "host_avail_min": None, "top_procs": []},
            "docker": {}, "disk": {}, "completeness": {}, **extra}


def test_render_adds_ocr_and_substage_sections_only_when_present():
    plain = P.render_table({}, [_scenario()], [])
    assert "### OCR" not in plain and "### 内訳" not in plain
    sub = P.substage_table({"ソースを解析しています": {"sec": 2.0, "n": 1}}, {"office_md": 4.5})
    ocr = {"ended_by": "settled", "t_first_sec": 10.0, "hits_at_t_first": 1, "t_all_sec": 80.0, "final_hits": 9, "expected": 10,
           "unread": 1, "jobs": {"succeeded": 12, "failed": 0, "cache_hits": 2,
                                 "processing_ms": {"n": 3, "median": 900, "p90": 1500, "max": 2000}},
           "publish_latency": {"n": 9, "median": 12.0, "p90": 20.0, "max": 25.0}, "worker_mem_max": 2 ** 30,
           "es": {"data_du": {"max": 3 * 2 ** 20, "end": 2 ** 20}, "index_max": {"sherpa-kb-x": 2 ** 20}}}
    text = P.render_table({}, [_scenario(substages=sub, ocr=ocr)], [])
    assert "| full | 4.5 | 2.0 | - |" in text and "で取れない段" in text
    assert "| full | settled | 10.0 | 1 | 80.0 | 9／10 | 1 | 12／0／2 | 900／1500／2000 | 12.0／20.0／25.0 | 1,024 |" in text
    assert "du 3／1" in text and "読み終えてから公開まで" in text


def test_compare_links_finds_shared_inodes():
    src = {"0/index/_0.cfs": (10, 2, 100), "0/index/segments_2": (11, 1, 5)}
    dst = {"0/index/_0.cfs": (10, 2, 100), "0/index/segments_3": (20, 1, 6)}
    assert E.compare_links(src, dst) == {"src_files": 2, "dst_files": 2, "shared_files": 1, "shared_bytes": 100,
                                         "dst_bytes": 106, "max_links": 2, "hardlinked": True}
    assert E.compare_links(src, {"x": (30, 1, 7)})["hardlinked"] is False


def test_clone_refuses_indices_outside_the_measurement_worlds():
    with pytest.raises(ValueError):
        E.measure("sherpa-kb-someone-else-abc")


def test_ocr_preflight_stops_without_models_before_touching_stores(monkeypatch):
    calls = []

    def fake_sh(argv, timeout=60, env=None):
        calls.append(argv)
        if "ocrcheck" in argv:
            out = '{"valid": false, "need": ["det", "rec"], "have": [], "profile": "sha256:x"}\n'
            return subprocess.CompletedProcess(argv, 0, out, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(O, "sh", fake_sh)
    monkeypatch.setattr(O.shutil, "which", lambda name: "/usr/bin/docker")
    args = C._args(["--ocr", "--ocr-models", "/nowhere/models"])
    why, info = O.preflight(args, "ingest_load_check.py", {})
    assert info == {} and "OCR のモデルがありません" in why and "det・rec" in why and "ダウンロードしません" in why
    assert not any(a[:2] == ["docker", "compose"] for a in calls)


def test_rewrite_with_ocr_reports_images_per_file_and_fixes_the_expected_count(tmp_path):
    rows, before = [], {}
    (tmp_path / "c" / "t").mkdir(parents=True)
    for i in range(1, 7):
        rel = f"t/説明資料_{i:06d}.pptx"
        n = G.build_file("pptx", i, 7, tmp_path / "c" / rel, ocr_mark=True)
        before.update({rel: n} if n else {})
        rows.append({"rel": rel, "kind": "pptx", "idx": str(i)})
    changed = C.rewrite_files(G, rows, tmp_path / "c", tmp_path / "w", 6, 7, 1, ocr_mark=True)
    want = {r["rel"]: G.build_file("pptx", int(r["idx"]), 7, tmp_path / "x.pptx", variant=1, ocr_mark=True) for r in rows}
    assert dict(changed) == want and sum(1 for n in want.values() if n) == 3 and len(before) == 4
    assert C.apply_ocr_rewrite(before, changed) == -1 and len(before) == 3
    images = {"a": 2, "b": 1}
    assert C.apply_ocr_rewrite(images, {"a": 0, "b": 2, "c": 3}) == 0 and images == {"b": 2, "c": 3}
    assert C.apply_ocr_rewrite(images, {"b": 0, "c": 0}) == -2 and images == {}


def test_rewritten_pictures_get_a_round_word_only_with_ocr_mark(tmp_path):
    assert G.ocr_diff_mark(2) == f"{G.OCR_DIFF_MARK}2"
    for kind in ("png", "pdf_scan"):
        base, first, second = (tmp_path / f"{n}-{kind}" for n in ("b", "1", "2"))
        G.build_file(kind, 3, 7, base, variant=1)
        G.build_file(kind, 3, 7, first, variant=1, ocr_mark=True)
        G.build_file(kind, 3, 7, second, variant=1, ocr_mark=True)
        assert first.read_bytes() == second.read_bytes() != base.read_bytes()
        assert G.OCR_DIFF_MARK.encode() not in first.read_bytes()


def test_diff_t_all_counts_only_the_rewritten_documents(monkeypatch):
    monkeypatch.setattr(P, "pg_dicts", lambda dsn, sql, params: [])
    series = [("diff", t, "search_hits.ocr", 10) for t in (0.0, 2.0, 40.0, 60.0)]
    series += [("diff", t, "search_hits.ocr_diff", v) for t, v in ((0.0, 0), (30.0, 0), (35.0, 1), (40.0, 2), (60.0, 2))]
    ctx = {"world": "w", "dsn": "d", "ocr_expected": 10, "ocr_diff_expected": 2}
    s = types.SimpleNamespace(db_t0=0.0, ocr_last={}, publish_seen={})
    out = O.summary(ctx, s, series, "diff", 5.0, ("settled", 60.0))
    assert out["t_all_sec"] == 40.0 and out["expected"] == 2 and out["final_hits"] == 2 and out["hits_at_t_first"] == 0
    assert out["term"] == "ocr_diff" and out["mark_total"] == {"expected": 10, "final_hits": 10}
    full = O.summary(ctx, s, [("full", 7.0, "search_hits.ocr", 10)], "full", 5.0, ("settled", 60.0))
    assert full["t_all_sec"] == 7.0 and full["term"] == "ocr" and "mark_total" not in full


class _Api:
    name = "API"

    def alive(self):
        return True


class _Workers:
    n = 1

    def running(self):
        return True

    def mem(self):
        return None


def _scenario_ctx(tmp_path) -> dict:
    (tmp_path / "run").mkdir()
    ctx = {"port": 1, "cookie": "", "world": "ingest-load-x", "corpus": tmp_path, "registered": False, "timeout": 30,
           "settle": 0, "changed": set(), "notes": [], "mark": "m", "diff_mark": "d", "mark_expected": 1, "es_prefix": "p-",
           "ocr": True, "ocr_mark": "QZOCRMARK", "ocr_expected": 3, "ocr_timeout": 3, "ocr_quiet": 0, "workdir": tmp_path,
           "dsn": "d", "api": _Api(), "ocr_workers": _Workers(), "worker": None}
    ctx["sample"] = {"ps_sec": 60, "disk_sec": 60, "search_sec": 60, "docker": False, "worker_pids": [], "es_prefix": "p-",
                     "disk_probes": {}, "ocr": True, "ocr_sec": 60, "dsn": "d", "world": ctx["world"], "ocr_mem": lambda: None}
    return ctx


def _fake_run(monkeypatch, status: str) -> None:
    idle = {**dict.fromkeys(P.OCR_SERIES, 0), "now": 0.0}
    monkeypatch.setattr(C, "_request", lambda *a, **k: (202, {"run_id": 1}))
    monkeypatch.setattr(C, "_pg", lambda db, sql, params=(), autocommit=False: [(status, {}, None)])
    monkeypatch.setattr(P, "es_req", lambda method, path, body=None, timeout=30: [] if path.startswith("/_cat/") else {})
    monkeypatch.setattr(P, "ocr_state", lambda dsn, world: (dict(idle), []))
    monkeypatch.setattr(P, "pg_dicts", lambda dsn, sql, params: [])
    monkeypatch.setattr(P, "neo4j_count", lambda world: 0)


def test_settled_with_failed_ocr_jobs_is_a_problem(monkeypatch, tmp_path):
    _fake_run(monkeypatch, "auto_published")
    monkeypatch.setattr(O, "wait_settled", lambda *args: ("settled", 5.0))
    rows = [{"status": "failed", "cache_hit": False, "processing_ms": None}]
    monkeypatch.setattr(P, "pg_dicts", lambda dsn, sql, params: rows if "SELECT status, cache_hit" in sql else [])
    problems = []
    C.run_scenario("full", _scenario_ctx(tmp_path), [], problems)
    assert problems == ["full: OCR の処理が 1 件失敗しました"]


def test_failed_expansion_before_first_job_is_a_problem(monkeypatch, tmp_path):
    _fake_run(monkeypatch, "auto_published")
    monkeypatch.setattr(O, "wait_settled", lambda *args: ("settled", 5.0))
    monkeypatch.setattr(P, "pg_dicts", lambda dsn, sql, params: [{"id": 1}] if "FROM ocr_refresh_runs" in sql else [])
    problems = []
    C.run_scenario("full", _scenario_ctx(tmp_path), [], problems)
    assert problems == ["full: OCR の展開が 1 件失敗しました"]


def test_failed_run_does_not_wait_for_ocr(monkeypatch, tmp_path):
    _fake_run(monkeypatch, "failed")
    problems: list = []
    out = C.run_scenario("full", _scenario_ctx(tmp_path), [], problems)
    assert out["status"] == "failed" and out["ocr"]["ended_by"] == "not_run"
    assert any("failed で終わりました" in p for p in problems)


@pytest.mark.parametrize("ended_by,word", [("timeout", "時間切れ"), ("ocr_worker_stopped", "OCR のワーカーが停止"),
                                           ("api_died", "API が停止"), ("settled", None)])
def test_unsettled_ocr_wait_is_a_problem_but_unread_marks_are_not(monkeypatch, tmp_path, ended_by, word):
    _fake_run(monkeypatch, "auto_published")
    monkeypatch.setattr(O, "wait_settled", lambda ctx, s, series, name: (ended_by, 5.0 if word is None else None))
    problems: list = []
    out = C.run_scenario("full", _scenario_ctx(tmp_path), [("full", 0.0, "search_hits.ocr", 1)], problems)
    assert out["status"] == "auto_published" and out["ocr"]["ended_by"] == ended_by
    assert out["ocr"]["expected"] == 3
    if word is None:
        assert problems == []
    else:
        assert len(problems) == 1 and word in problems[0] and ended_by in problems[0]


def test_ocr_budget_uses_the_measured_settings(monkeypatch, tmp_path):
    seen = []

    def fake_sh(argv, timeout=60, env=None):
        seen.append(env)
        return subprocess.CompletedProcess(argv, 0, "SHERPA_OCR_THREADS_RESOLVED=1\nSHERPA_OCR_CPUS_RESOLVED=2\nOTHER=x\n", "")

    monkeypatch.setattr(O, "sh", fake_sh)
    monkeypatch.setenv("SHERPA_OCR_THREADS", "8")
    monkeypatch.setenv("SHERPA_OCR_CPUS", "4")
    args = C._args(["--ocr", "--ocr-workers", "3", "--legacy-backend", "none", "--env", "SHERPA_OCR_THREADS=1",
                    "--env", "SHERPA_OCR_MODEL=medium", "--env", "SHERPA_MD_WORKERS=2"])
    child_env, _parallel = C._child_env(tmp_path, args)
    got = O.budget({"PATH": "/bin"}, child_env, args.ocr_workers)
    assert got == {"SHERPA_OCR_THREADS_RESOLVED": "1", "SHERPA_OCR_CPUS_RESOLVED": "2"}
    assert seen == [{"PATH": "/bin", "SHERPA_OCR_THREADS": "1", "SHERPA_OCR_MODEL": "medium", "SHERPA_OCR_WORKERS": "3"}]


def test_workers_and_meta_share_the_budget(monkeypatch, tmp_path):
    def no_bash(argv, timeout=60, env=None):
        assert argv[0] != "bash", "割り振りを計算し直しています"
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(O, "sh", no_bash)
    monkeypatch.setattr(P, "es_req", lambda *a, **k: {"version": {"number": "9"}})
    budget = {"SHERPA_OCR_THREADS_RESOLVED": "1", "SHERPA_OCR_MEMORY_LIMIT": "2048m"}
    ctx = {"workdir": tmp_path, "repo": str(tmp_path), "ocr_network": "n", "rid": "r", "corpus": tmp_path, "ocr_cache": tmp_path,
           "ocr_budget": budget, "scenarios": ["full"], "diff_k": 1, "es_prefix": "p-", "world": "w"}
    env = {"SHERPA_DERIVED_DIR": "d", "SHERPA_OBSERVATION_DIR": "o"}
    workers = O.OcrWorkers(ctx, env, 1, {}, "db")
    assert workers.env["SHERPA_OCR_THREADS_RESOLVED"] == "1" and workers.env["SHERPA_OCR_MEMORY_LIMIT"] == "2048m"
    meta = C._meta(C._args(["--ocr"]), ctx, {}, {}, "コピー")
    assert "2048m" in meta["OCR"]


def test_budget_wins_over_a_larger_memory_limit_given_with_env(monkeypatch, tmp_path):
    monkeypatch.setattr(O, "sh", lambda argv, timeout=60, env=None: subprocess.CompletedProcess(argv, 0, "", ""))
    budget = {"SHERPA_OCR_MEMORY_LIMIT": "2048m"}
    ctx = {"workdir": tmp_path, "repo": str(tmp_path), "ocr_network": "n", "rid": "r", "corpus": tmp_path, "ocr_cache": tmp_path,
           "ocr_budget": budget, "scenarios": ["full"], "diff_k": 1, "es_prefix": "p-", "world": "w"}
    env = {"SHERPA_DERIVED_DIR": "d", "SHERPA_OBSERVATION_DIR": "o", "SHERPA_OCR_MEMORY_LIMIT": "4g"}
    assert O.OcrWorkers(ctx, env, 1, {}, "db").env["SHERPA_OCR_MEMORY_LIMIT"] == "2048m"


def test_remove_keeps_stdout_and_stderr_of_the_worker_logs(monkeypatch, tmp_path):
    def fake_sh(argv, timeout=60, env=None):
        if "logs" in argv:
            return subprocess.CompletedProcess(argv, 0, "out-line\n", "err-line\n")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(O, "sh", fake_sh)
    workers = object.__new__(O.OcrWorkers)
    workers.cids, workers.base, workers.env, workers.project = ["c1"], ["docker", "compose"], {}, "p"
    assert workers.remove(tmp_path / "log" / "ocr-worker.log") == []
    text = (tmp_path / "log" / "ocr-worker.log").read_text(encoding="utf-8")
    assert "out-line" in text and "err-line" in text


def test_search_samples_of_one_round_share_the_time(monkeypatch):
    clock = [100.0]

    def fake_es(method, path, body=None, timeout=30):
        clock[0] += 0.06
        if path.startswith("/_cat/aliases/"):
            return [{"alias": "a"}]
        return {"aggregations": {"d": {"value": 1}}}

    monkeypatch.setattr(P, "time", types.SimpleNamespace(monotonic=lambda: clock[0], time=lambda: 0.0))
    monkeypatch.setattr(P, "es_req", fake_es)
    series: list = []
    s = P.Sampler("full", {"ps_sec": 1, "disk_sec": 1, "search_sec": 1, "es_prefix": "p-",
                           "search_terms": {"mark": "m", "ocr": "o", "ocr_diff": "q"}}, series)
    s._search()
    assert [m for _l, _t, m, _v in series] == ["search_hits.mark", "search_hits.ocr", "search_hits.ocr_diff"]
    assert len({t for _l, t, _m, _v in series}) == 1


class _FakeEs:
    """ES の HTTP の代わり。索引は名前から uuid への辞書で持つ。"""

    def __init__(self, src: str, clone_error: BaseException | None = None, health_error: BaseException | None = None):
        self.src, self.indices, self.blocked, self.calls = src, {src: "u0"}, False, []
        self.clone_error, self.health_error = clone_error, health_error

    def __call__(self, method, path, body=None, timeout=30):
        self.calls.append((method, path))
        name = path[1:].split("/", 1)[0].split("?", 1)[0]
        if path.startswith("/_cat/indices/"):
            names = path.split("/")[3].split("?")[0].split(",")
            return [{"index": n, "uuid": self.indices[n], "store.size": "100", "docs.count": "1"} for n in names
                    if n in self.indices]
        if path.endswith("/_block/write"):
            self.blocked = True
        elif path.endswith("/_settings"):
            self.blocked = False
        elif "/_clone/" in path:
            if self.clone_error:
                raise self.clone_error
            self.indices[path.rsplit("/", 1)[1]] = "u1"
        elif path.startswith("/_cluster/health/"):
            if self.health_error:
                raise self.health_error
            return {"status": "green"}
        elif path.startswith("/_cat/recovery/"):
            if path.split("/")[3].split("?")[0] not in self.indices:
                raise urllib.error.HTTPError(path, 404, "Not Found", None, None)
            return []
        elif method == "DELETE":
            if name not in self.indices:
                raise urllib.error.HTTPError(path, 404, "Not Found", None, None)
            del self.indices[name]
        return {"acknowledged": True}


def _fake_es(monkeypatch, es: _FakeEs) -> None:
    monkeypatch.setattr(P, "es_req", es)
    monkeypatch.setattr(P, "es_container", lambda: None)
    monkeypatch.setattr(P, "es_data_path", lambda: None)


SRC = "sherpa-kb-ingest-load-ab12-1"


def test_clone_failure_skips_measuring_unblocks_and_cleans_up(monkeypatch):
    es = _FakeEs(SRC, clone_error=urllib.error.HTTPError("x", 400, "Bad Request", None, None))
    _fake_es(monkeypatch, es)
    out = E.measure(SRC)
    assert not es.blocked and set(es.indices) == {SRC} and out["deleted"] is True
    assert any("複製に失敗" in p for p in out["problems"]) and any("測りをとばしました" in p for p in out["problems"])
    assert not any(path.startswith("/_cat/recovery/") for _m, path in es.calls)


def test_interrupt_after_clone_still_unblocks_and_deletes_the_copy(monkeypatch):
    es = _FakeEs(SRC, health_error=KeyboardInterrupt())
    _fake_es(monkeypatch, es)
    with pytest.raises(KeyboardInterrupt):
        E.measure(SRC)
    assert not es.blocked and set(es.indices) == {SRC}


def test_delete_treats_missing_copy_as_gone(monkeypatch):
    es = _FakeEs(SRC)
    _fake_es(monkeypatch, es)
    problems: list = []
    assert E._delete(f"{SRC}-cloneprobe-x", problems) is True and problems == []


def test_clone_probe_failure_is_recorded_not_raised(monkeypatch):
    def down(*a, **k):
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(P, "es_req", down)
    problems: list = []
    assert C._clone_probe({"world": "ingest-load-ab12"}, problems) == {}
    assert len(problems) == 1 and problems[0].startswith("ES の複製の測定: ") and "URLError" in problems[0]


def test_settled_waits_quiet_seconds_after_the_queue_became_empty(monkeypatch):
    clock = {"t": 100.0}
    monkeypatch.setattr(O.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(O.time, "sleep", lambda sec: clock.update(t=clock["t"] + sec))
    monkeypatch.setattr(O.probe, "ocr_idle", lambda last: True)
    monkeypatch.setattr(O.probe, "last_change", lambda series, name, metric: 0.0)
    alive = types.SimpleNamespace(alive=lambda: True, running=lambda: True)
    ctx = {"ocr_timeout": 1000.0, "ocr_quiet": 30.0, "api": alive, "ocr_workers": alive}
    s = types.SimpleNamespace(t0=0.0, ocr_last={})
    ended, at = O.wait_settled(ctx, s, [], "full")
    assert ended == "settled" and at >= 130.0


MEMINFO = "MemTotal:       16384000 kB\nMemFree:         1000 kB\nMemAvailable:    8192000 kB\n"


def test_vm_meminfo_reads_available_and_total_inside_the_es_container(monkeypatch):
    seen = []

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, MEMINFO, "")

    monkeypatch.setattr(P.subprocess, "run", fake_run)
    assert P.vm_meminfo("es-1") == (8192000 * 1024, 16384000 * 1024)
    assert seen == [["docker", "exec", "es-1", "cat", "/proc/meminfo"]]
    monkeypatch.setattr(P.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(argv, 1, "", "no such container"))
    assert P.vm_meminfo("gone") == (None, None)
    series: list = []
    monkeypatch.setattr(P, "vm_meminfo", lambda c: (5, 10))
    s = P.Sampler("full", {"ps_sec": 1, "disk_sec": 1, "search_sec": 1, "docker_sec": 5, "vm_container": "es-1"}, series)
    s._vm_mem()
    assert [(m, v) for _l, _t, m, v in series] == [("vm_mem_available_bytes", 5), ("vm_mem_total_bytes", 10)]


def test_seconds_below_the_answer_reserve_hold_each_sample_until_the_next():
    gib = 1024 ** 3
    assert P.reserve_bytes(16 * gib) == int(1.6 * gib) and P.reserve_bytes(8 * gib) == int(1.5 * gib)
    assert P.reserve_bytes(None) is None
    total = [("full", t, "vm_mem_total_bytes", 16 * gib) for t in (0.0, 5.0, 10.0, 15.0, 20.0)]
    avail = [("full", t, "vm_mem_available_bytes", v) for t, v in
             ((0.0, 4 * gib), (5.0, 1 * gib), (10.0, 1.5 * gib), (15.0, 3 * gib), (20.0, 1 * gib))]
    other = [("diff", 0.0, "vm_mem_available_bytes", 0), ("diff", 99.0, "vm_mem_available_bytes", 0)]
    out = O.mem_modes({}, types.SimpleNamespace(t0=0.0), total + avail + other, "full")
    assert out["below_reserve_sec"] == 10.0 and out["vm_avail_min"] == 1 * gib and out["reserve_bytes"] == int(1.6 * gib)
    assert out["ocr_paused_sec"] is None and out["memory_yields"] is None and out["memory_wait_sec"] is None
    none = O.mem_modes({}, types.SimpleNamespace(t0=0.0), [], "full")
    assert none["below_reserve_sec"] is None and none["vm_total"] is None


def test_oom_state_collects_oom_killed_and_restarts(monkeypatch):
    seen = []

    def fake_sh(argv, timeout=60, env=None):
        seen.append(argv)
        out = "/es-1\tfalse\t3\ttrue\n/ocr-1\ttrue\t1\tfalse\nError: No such object: gone\n"
        return subprocess.CompletedProcess(argv, 1, out, "")

    monkeypatch.setattr(O, "sh", fake_sh)
    got = O.oom_state(["es-1", "ocr-1", "gone"], {"es-1": {"restarts": 2}})
    assert seen[0][:3] == ["docker", "inspect", "-f"] and seen[0][4:] == ["es-1", "ocr-1", "gone"]
    assert got == {"es-1": {"oom_killed": False, "restarts": 3, "running": True, "restarts_during": 1},
                   "ocr-1": {"oom_killed": True, "restarts": 1, "running": False, "restarts_during": None}}
    assert O.oom_state([]) == {}


def _docker(calls: list, states: dict, fail: tuple = ()):
    """`docker inspect` に `states`（cid → (Running, OOMKilled, 終了コード)）を返し、stop・start を記録する偽物。"""
    def sh(argv, timeout=60, env=None):
        if argv[1] == "inspect":
            out = "".join(f"{c}\t/{c}-name\t{str(r).lower()}\t{str(o).lower()}\t{e}\n" for c, (r, o, e) in states.items())
            return subprocess.CompletedProcess(argv, 0, out, "")
        calls.append([argv[1], *(argv[4:] if argv[1] == "stop" else argv[2:])])
        return subprocess.CompletedProcess(argv, 1 if argv[1] in fail else 0, "", "denied" if argv[1] in fail else "")
    return sh


def test_es_pause_stops_on_entering_the_es_stage_and_starts_on_leaving(monkeypatch):
    calls, clock = [], {"t": 100.0}
    monkeypatch.setattr(O.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(O, "sh", _docker(calls, {"c1": (True, False, 0), "c2": (True, False, 0)}))
    stages = iter([False, True, True, False, False, True])
    pause = O.EsPause(types.SimpleNamespace(cids=["c1", "c2"]), lambda: next(stages), lambda: 2)
    for t in (100.0, 101.0, 102.0, 110.0, 111.0, 120.0):
        clock["t"] = t
        pause.tick()
    assert [c[0] for c in calls] == ["stop", "start", "stop"] and pause.paused
    clock["t"] = 125.0
    assert pause.stopped_sec(0.0, 125.0) == 14.0 and pause.stopped_sec(105.0, 122.0) == 7.0
    assert pause.close() == {"spans": 2, "total_sec": 14.0, "interrupted_jobs": 4, "down_before_stop": {}, "errors": []}
    assert calls[-1] == ["start", "c1", "c2"] and not pause.paused


def test_es_pause_does_not_restart_a_worker_that_was_already_down(monkeypatch):
    calls = []
    monkeypatch.setattr(O, "sh", _docker(calls, {"c1": (True, False, 0), "c2": (False, True, 137)}))
    stages = iter([True, False])
    pause = O.EsPause(types.SimpleNamespace(cids=["c1", "c2"]), lambda: next(stages))
    pause.tick()
    pause.tick()
    assert calls == [["stop", "c1"], ["start", "c1"]]
    assert pause.close()["down_before_stop"] == {"c2-name": {"oom_killed": True, "exit_code": "137"}}


def test_es_pause_still_starts_after_a_failed_stop_and_waiting_tolerates_the_pause(monkeypatch):
    calls = []
    monkeypatch.setattr(O, "sh", _docker(calls, {"c1": (True, False, 0)}, fail=("stop",)))
    stages = iter([True, False])
    pause = O.EsPause(types.SimpleNamespace(cids=["c1"]), lambda: next(stages))
    pause.tick()
    assert pause.paused and any("止められません" in e for e in pause.errors)
    pause.tick()
    assert calls == [["stop", "c1"], ["start", "c1"]] and not pause.paused
    clock = {"t": 0.0}
    monkeypatch.setattr(O.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(O.time, "sleep", lambda sec: clock.update(t=clock["t"] + sec))
    monkeypatch.setattr(O.probe, "ocr_idle", lambda last: False)
    monkeypatch.setattr(O.probe, "last_change", lambda series, name, metric: None)
    stopped = types.SimpleNamespace(alive=lambda: True, running=lambda: False)
    ctx = {"ocr_timeout": 5.0, "ocr_quiet": 1.0, "api": stopped, "ocr_workers": stopped,
           "es_pause": types.SimpleNamespace(paused=True)}
    assert O.wait_settled(ctx, types.SimpleNamespace(t0=0.0, ocr_last={}), [], "full")[0] == "timeout"
    ctx["es_pause"], clock["t"] = None, 0.0
    assert O.wait_settled(ctx, types.SimpleNamespace(t0=0.0, ocr_last={}), [], "full")[0] == "ocr_worker_stopped"


def test_heartbeat_counters_survive_restarts_and_old_code_shows_none(monkeypatch):
    beats = iter([[{"worker_id": "w0", "metadata": {"memory_wait": False, "memory_yields": 0, "memory_resumes": 0}},
                   {"worker_id": "w1", "metadata": {"memory_wait": True, "memory_yields": 2, "memory_resumes": 1}}],
                  [{"worker_id": "w1", "metadata": {"memory_wait": True, "memory_yields": 1, "memory_resumes": 0}}],
                  []])
    monkeypatch.setattr(P, "ocr_heartbeats", lambda dsn: next(beats))
    clock = {"t": 0.0}
    monkeypatch.setattr(P, "time", types.SimpleNamespace(monotonic=lambda: clock["t"], time=lambda: 0.0))
    series: list = []
    s = P.Sampler("full", {"ps_sec": 1, "disk_sec": 1, "search_sec": 1, "dsn": "d"}, series)
    for t in (0.0, 10.0, 30.0):
        clock["t"] = t
        s._ocr_hb()
    out = O.mem_modes({}, types.SimpleNamespace(t0=0.0), series, "full")
    assert out["memory_yields"] == 3 and out["memory_resumes"] == 1 and out["memory_wait_sec"] == 30.0
    old = [("full", 0.0, "ocr.memory_wait_workers", None), ("full", 5.0, "ocr.memory_wait_workers", 0)]
    got = O.mem_modes({}, types.SimpleNamespace(t0=0.0), old, "full")
    assert got["memory_wait_sec"] is None and got["memory_yields"] is None
    text = P.render_table({}, [_scenario(mem_modes=got)], [], {"oom": {"es-1": {"oom_killed": False, "restarts": 0,
                                                                              "running": True, "restarts_during": 0}}})
    assert "| full | - | - | - | - | - | なし | なし | なし |" in text
    assert "es-1 OOMKilled False・再起動 0 回（測定中 +0）・動いている" in text


def test_pause_during_es_needs_ocr():
    assert C.main(["--ocr-pause-during-es"]) == 2
    assert C._args(["--ocr", "--ocr-pause-during-es"]).ocr_pause_during_es


def test_publish_latency_counts_documents_published_after_the_request(monkeypatch):
    monkeypatch.setattr(P, "pg_dicts", lambda dsn, sql, params: [])
    seen = {("a", "h1"): (-3.0, 0.5), ("b", "h2"): (40.0, 30.0), ("c", "h3"): (120.0, 600.0)}
    s = types.SimpleNamespace(db_t0=0.0, ocr_last={}, publish_seen=seen)
    ctx = {"world": "w", "dsn": "d", "ocr_expected": 3}
    out = O.summary(ctx, s, [], "full", 100.0, ("timeout", None))
    assert out["publish_latency"]["n"] == 2 and out["publish_latency"]["max"] == 600.0


def test_publish_latency_skips_documents_published_before_the_request_or_without_reading(monkeypatch):
    rounds = iter([[{"source_rel_path": "x", "published_hash": "sha256:old", "published": 1.0, "read_done": 0.5}],
                   [{"source_rel_path": "x", "published_hash": "sha256:old", "published": 1.0, "read_done": 0.5},
                    {"source_rel_path": "x2", "published_hash": "sha256:new", "published": 9.0, "read_done": 7.5},
                    {"source_rel_path": "y", "published_hash": "sha256:empty", "published": 5.0, "read_done": None}]])
    monkeypatch.setattr(P, "ocr_state", lambda dsn, world: ({"now": 10.0}, next(rounds)))
    s = P.Sampler("diff", {"ps_sec": 1, "disk_sec": 1, "search_sec": 1, "dsn": "d", "world": "w"}, [])
    s._ocr()
    s._ocr()
    assert {key: lat for key, (_pub, lat) in s.publish_seen.items()} == {("x2", "sha256:new"): 1.5}


def test_ocr_terms_are_counted_in_the_plain_text_tree(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "x.pdf.ocr.md").write_text("# 原本: a/x.pdf QZOCRMARK\n## 画像 p\n本文 QZOCRMARK\n", encoding="utf-8")
    (tmp_path / "a" / "y.pdf.ocr.md").write_text("# 原本: a/y.pdf QZOCRMARK\n## 画像 p\n別の文字\n", encoding="utf-8")
    assert P.ocr_text_distinct(tmp_path, "QZOCRMARK") == 1
    assert P.ocr_text_distinct(tmp_path / "none", "QZOCRMARK") == 0


def test_substages_cross_compressed_log_boundary(tmp_path, monkeypatch):
    import gzip
    from datetime import datetime
    monkeypatch.setitem(sys.modules, "ingest_load_probe", P)
    folder = tmp_path / "run"
    folder.mkdir()
    started = _log("00,000", "ソースを解析しています を始めます run_id=42")
    ended = _log("02,000", "ソースを解析しています が終わりました run_id=42")
    (folder / "convert-20261212-100001.log.gz").write_bytes(gzip.compress(started.encode()))
    (folder / "convert.log").write_text(ended)
    scenario = types.SimpleNamespace(wall_t0=datetime(2026, 12, 12, 10).timestamp(), t0=0)
    result = C._substages({"workdir": tmp_path}, scenario, {"end": 3}, {})
    assert result["wanted"]["graph_defs"] == 2.0
