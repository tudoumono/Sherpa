"""取り込みの測定（`scripts/bench/ingest_load_check.py`・`scripts/bench/ingest_load_probe.py`）と架空の資料の生成（`scripts/bench/gen_office_corpus.py`）の、
ストアなしで確かめられる部分（読み取りの形・集計・表・件数の割り振り・明細・PDF・差し替え）。"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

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
_load("ingest_load_ocr")
C = _load("ingest_load_check")
G = _load("gen_office_corpus", "scripts/bench")


def test_parse_vm_stat_sums_free_inactive_speculative():
    text = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
            "Pages free:                                    100.\nPages active:  5.\n"
            "Pages inactive:                                 20.\nPages speculative:                3.\n")
    assert P.parse_vm_stat(text) == 16384 * 123
    assert P.parse_vm_stat("garbage") is None


def test_parse_meminfo_and_sizes():
    assert P.parse_meminfo("MemTotal: 10 kB\nMemAvailable:    2048 kB\n") == 2048 * 1024
    assert P.parse_meminfo("MemTotal: 10 kB\n") is None
    assert P.parse_size("1.5GiB") == int(1.5 * 1024 ** 3)
    assert P.parse_size("249.1MiB") == int(249.1 * 1024 ** 2)
    assert P.parse_size("5.7kb") == 5700 and P.parse_size("12b") == 12
    assert P.parse_size("--") is None


def test_parse_docker_mem_reads_used_part():
    out = "a-es-1\t4.161GiB / 15.35GiB\nb-pg-1\t249.1MiB / 15.35GiB\nbroken\n"
    assert P.parse_docker_mem(out) == {"a-es-1": int(4.161 * 1024 ** 3), "b-pg-1": int(249.1 * 1024 ** 2)}


def test_index_prefix_matches_the_app_index_name():
    from sherpa.es import base
    world = "ingest-load-ab12cd34"
    assert base._index(world).startswith(P.index_prefix(world))


def test_tracker_roles_by_parent_chain_and_group():
    rows = [{"pid": 10, "ppid": 1, "pgid": 10, "rss_kb": 100, "started": "a", "comm": "/x/python"},
            {"pid": 11, "ppid": 10, "pgid": 10, "rss_kb": 50, "started": "b", "comm": "/x/soffice.bin"},
            {"pid": 12, "ppid": 1, "pgid": 10, "rss_kb": 30, "started": "c", "comm": "orphan"},
            {"pid": 13, "ppid": 11, "pgid": 13, "rss_kb": 20, "started": "d", "comm": "grandchild"},
            {"pid": 20, "ppid": 1, "pgid": 20, "rss_kb": 70, "started": "e", "comm": "uvicorn"},
            {"pid": 30, "ppid": 1, "pgid": 30, "rss_kb": 999, "started": "f", "comm": "other"}]
    t = P.Tracker()
    now = t.add(rows, {10}, 20)
    assert now == {"worker": 100, "children": 100, "api": 70, "procs": 4}
    assert t.top(1) == [{"comm": "python", "role": "worker", "max_rss_kb": 100}]
    assert list(t.by_comm())[:2] == ["python", "uvicorn"]


def test_series_stats_and_first_time():
    series = [("full", 0.0, "m", 1), ("full", 1.0, "m", 5), ("full", 2.0, "m", 3), ("diff", 0.0, "m", 9),
              ("full", 3.0, "x", None)]
    assert P.series_stats(series, "full") == {"m": {"max": 5, "min": 1, "last": 3, "n": 3}}
    assert P.first_time(series, "full", "m", 3) == 1.0
    assert P.first_time(series, "full", "m", 6) is None


def _scenario(name: str) -> dict:
    return {"scenario": name, "status": "auto_published", "times": {"total_sec": 12.0, "claim_sec": 1.5, "run_sec": 10.5,
                                                                   "worker_exit_sec": 13.0},
            "search": {"first_hit_sec": 11.0, "all_hit_sec": None}, "stages": {"scanning": 1.0, "es_index": 4.0},
            "stages_order": ["scanning", "es_index"],
            "memory": {"worker_tree_max_kb": 2048, "children_max_kb": 1024, "api_max_kb": 512, "host_avail_min": 2 ** 30,
                       "top_procs": [{"comm": "python", "role": "worker", "max_rss_kb": 2048}]},
            "docker": {"es": 2 ** 30}, "disk": {"derived": {"max": 3 * 2 ** 20, "end": 2 ** 20}},
            "completeness": {"documents": 7, "es_docs": 40, "es_distinct_docs": 6, "mark_docs": 5, "mark_expected": 5,
                             "diff_docs": None, "diff_expected": None, "neo4j_nodes": 30},
            "run_flags": {"ocr_pending": 3}}


def test_render_table_lists_each_section():
    text = P.render_table({"コミット": "x 1"}, [_scenario("full")], ["失敗"])
    assert "| full | auto_published | 12.0 | 1.5 | 10.5 | 13.0 | 11.0 | - |" in text
    assert "| full | 1.0 | 4.0 |" in text
    assert "| full | 2 | 1 | 2（python・ワーカー） | 0 | 1,024 |" in text
    assert "| 派生物 |" in text and "| full | 3／1 |" in text
    assert "| full | 7 | 40 | 6 | 5／5 | None／None | 30 |" in text
    assert "- 失敗" in text and '- full の取り込みの注記（理由ごとの件数）: {"ocr_pending": 3}' in text


def test_flag_reasons_counts_reason_heads():
    flags = [{"reason": "es_index_failed:Timeout@x"}, {"reason": "es_index_failed:Y"}, {"action": "warn"}, None]
    assert C.flag_reasons(flags) == {"es_index_failed": 2, "warn": 1, "?": 1}


def test_claimed_pid_and_fake_vector():
    assert C.claimed_pid("ingest:host.local:26588:2e2dca") == 26588
    assert C.claimed_pid(None) is None
    v = C.fake_vector("本文", 16)
    assert len(v) == 16 and v == C.fake_vector("本文", 16) and v != C.fake_vector("別", 16)


def test_guard_stops_orphan_cleanup_and_fakes_embeddings(monkeypatch):
    from sherpa import embeddings, reconcile
    for mod, name in ((reconcile, "reconcile_derivatives"), (embeddings, "cfg"), (embeddings, "embed")):
        monkeypatch.setattr(mod, name, getattr(mod, name))
    C._guard("fake", 8)
    assert reconcile.reconcile_derivatives() == {"skipped": "ingest_load_check", "deleted": []}
    ec = embeddings.cfg(None, system_settings={})
    assert ec == {"provider": C.FAKE_PROVIDER, "model": f"{C.FAKE_PROVIDER}-8", "dim": 8}
    assert embeddings.embed(["a", "b"], ec) == [C.fake_vector("a", 8), C.fake_vector("b", 8)]


def test_split_counts_and_plan_are_deterministic():
    mix = G.parse_mix("pdf_big=0,jpg=10")
    assert "pdf_big" not in mix and mix["jpg"] == 10
    counts = G.split_counts(1000, mix)
    assert sum(counts.values()) == 1000
    plan = G.plan_files(counts, 7)
    assert plan == G.plan_files(counts, 7) and plan != G.plan_files(counts, 8)
    assert len({rel for _k, _i, rel in plan}) == len(plan) == 1000 - counts["source"]
    assert {rel.split("/")[0] for _k, _i, rel in plan} == set(G.TOPS)
    with pytest.raises(ValueError):
        G.parse_mix("exe=3")
    assert G.source_split(3) == {} and sum(G.source_split(250).values()) == 250


def test_summarize_counts_kinds_ext_and_searchable():
    rows = [("a/x.docx", "docx", 0, 10, "h1"), ("a/y.pdf", "pdf_scan", 0, 30, "h2"), ("b/z.cbl", "source", -1, 5, "h3")]
    m = G.summarize(rows)
    assert m["kinds"]["docx"] == {"files": 1, "bytes": 10} and m["ext"][".pdf"] == {"files": 1, "bytes": 30}
    assert m["total"] == {"files": 3, "bytes": 45} and m["searchable_expected"] == 1
    assert m["digest"] == G.summarize(list(reversed(rows)))["digest"]


def test_pdf_has_text_layer_with_mark(tmp_path):
    import pypdfium2
    path = tmp_path / "r.pdf"
    G.build_file("pdf", 3, 7, path)
    G.build_file("pdf", 3, 7, tmp_path / "again.pdf")
    assert path.read_bytes() == (tmp_path / "again.pdf").read_bytes()
    doc = pypdfium2.PdfDocument(str(path))
    assert G.MARK in doc[0].get_textpage().get_text_range()


def test_rewrite_files_replaces_copy_without_touching_original(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    rows = []
    for i in range(4):
        rel = f"t/メモ_{i:06d}.txt"
        for base in (src, dst):
            (base / "t").mkdir(parents=True, exist_ok=True)
        G.build_file("text", i, 7, src / rel)
        (dst / rel).hardlink_to(src / rel)
        rows.append({"rel": rel, "kind": "text", "idx": str(i)})
    rows.append({"rel": "t/p.png", "kind": "png", "idx": "0"})
    changed = C.rewrite_files(G, rows, dst, tmp_path / "w", 2, 7, 1)
    assert len(changed) == 2 and all(rel.endswith(".txt") for rel in changed)
    for rel in changed:
        assert G.DIFF_MARK in (dst / rel).read_text(encoding="utf-8")
        assert G.DIFF_MARK not in (src / rel).read_text(encoding="utf-8")


def test_office_files_are_byte_identical_for_same_seed(tmp_path):
    for kind in ("docx", "xlsx", "pptx"):
        a, b = tmp_path / f"a.{kind}", tmp_path / f"b.{kind}"
        G.build_file(kind, 5, 7, a)
        G.build_file(kind, 5, 7, b)
        assert a.read_bytes() == b.read_bytes()


def test_all_hit_uses_the_last_approximate_value_when_the_exact_count_reaches_the_expected():
    series = [("full", t, "search_hits.mark", v) for t, v in ((10.0, 0), (20.0, 6204), (30.0, 6204))]
    st = P.series_stats(series, "full")
    assert C._all_hit(series, "full", "mark", 6206, {"mark_docs": 6206}, st) == 20.0
    assert C._all_hit(series, "full", "mark", 6206, {"mark_docs": 6205}, st) is None
    assert C._all_hit(series, "full", None, None, {}, st) is None


@pytest.mark.parametrize("world", ["", "w", "ingest-load-", "ingest-load-xyz12345", "ingest-load-0123abcd-x", "prod", None])
def test_purge_refuses_non_measurement_world_and_deletes_nothing(monkeypatch, tmp_path, world):
    monkeypatch.setitem(sys.modules, "ingest_load_probe", P)
    calls = []
    monkeypatch.setattr(P, "es_req", lambda *a, **k: calls.append(("es", a)))
    monkeypatch.setattr(P, "neo4j_query", lambda *a, **k: calls.append(("neo4j", a)) or [[0]])
    monkeypatch.setattr(C, "_pg", lambda *a, **k: calls.append(("pg", a)))
    problems, notes = [], []
    C.purge(world, tmp_path, problems, notes)
    assert calls == [] and tmp_path.exists()
    assert problems and "何も消していません" in problems[0]
    with pytest.raises(ValueError):
        P.neo4j_delete(world)
    with pytest.raises(ValueError):
        P.es_delete_world(world)
    assert calls == []


@pytest.mark.parametrize("state", [None, "{", '{"world": "ingest-load-0123abcd", "db": "sherpa"}', '["ingest-load-0123abcd"]'])
def test_cleanup_only_refuses_missing_or_foreign_state(monkeypatch, tmp_path, state):
    calls = []
    monkeypatch.setattr(C, "purge", lambda *a, **k: calls.append(a))
    if state is not None:
        (tmp_path / "state.json").write_text(state, encoding="utf-8")
    assert C._cleanup_only(tmp_path) == 2
    assert calls == [] and tmp_path.exists()


def test_cleanup_only_purges_measurement_world(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(C, "purge", lambda world, wd, problems, notes: calls.append(world))
    (tmp_path / "state.json").write_text('{"world": "ingest-load-0123abcd", "db": "%s"}' % C.LOAD_DB, encoding="utf-8")
    assert C._cleanup_only(tmp_path) == 0 and calls == ["ingest-load-0123abcd"]


def test_es_delete_world_deletes_only_that_worlds_indices(monkeypatch):
    import hashlib
    world = "ingest-load-0123abcd"
    mine = f"sherpa-kb-{world}-{hashlib.sha1(world.encode()).hexdigest()[:10]}"
    names = [mine, mine + "-g1797467526018", "sherpa-kb-ingest-load-0123abcd-prod-5d2a514f15-g1",
             "sherpa-kb-ingest-load-0123abcd-0000000000", mine + "-gx", mine + "-g1-old"]
    monkeypatch.setattr(P, "es_indices", lambda prefix: [{"index": n} for n in names if n.startswith(prefix)])
    deleted = []
    monkeypatch.setattr(P, "es_req", lambda method, path, *a, **k: deleted.append((method, path)))
    assert P.es_delete_world(world) == [mine, mine + "-g1797467526018"]
    assert deleted == [("DELETE", "/" + mine), ("DELETE", "/" + mine + "-g1797467526018")]


def _fake_pg(dbs: dict, calls: list):
    def pg(db, sql, params=(), autocommit=False):
        calls.append((db, sql))
        if "pg_database" in sql:
            return [(1,)] if params[0] in dbs else []
        if "to_regclass" in sql:
            return [("worlds",)]
        if "FROM public.worlds" in sql:
            return [(w,) for w in dbs[db]]
        return None
    return pg


def test_purge_keeps_db_when_another_world_is_loaded(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "ingest_load_probe", P)
    world = "ingest-load-0123abcd"
    calls = []
    monkeypatch.setattr(P, "es_world_indices", lambda w: [])
    monkeypatch.setattr(P, "es_delete_world", lambda w: [])
    monkeypatch.setattr(P, "neo4j_delete", lambda w: 0)
    monkeypatch.setattr(P, "neo4j_count", lambda w: 0)
    monkeypatch.setattr(C, "_pg", _fake_pg({C.LOAD_DB: [world, "ingest-load-89abcdef"]}, calls))
    problems = []
    C.purge(world, None, problems, [])
    assert not any("DROP DATABASE" in sql for _, sql in calls)
    assert problems and "ingest-load-89abcdef" in problems[0]
    calls.clear()
    monkeypatch.setattr(C, "_pg", _fake_pg({C.LOAD_DB: [world]}, calls))
    problems = []
    C.purge(world, None, problems, [])
    assert any("DROP DATABASE" in sql for _, sql in calls) and problems == []


def test_purge_residual_check_ignores_other_world_with_same_head(monkeypatch):
    monkeypatch.setitem(sys.modules, "ingest_load_probe", P)
    import hashlib
    world = "ingest-load-0123abcd"
    other = "sherpa-kb-ingest-load-0123abcd-prod-5d2a514f15-g1"
    mine = f"sherpa-kb-{world}-{hashlib.sha1(world.encode()).hexdigest()[:10]}"
    live = [mine, other]
    monkeypatch.setattr(P, "es_indices", lambda prefix: [{"index": n} for n in live if n.startswith(prefix)])
    monkeypatch.setattr(P, "es_req", lambda method, path, *a, **k: live.remove(path[1:]))
    monkeypatch.setattr(P, "neo4j_delete", lambda w: 0)
    monkeypatch.setattr(P, "neo4j_count", lambda w: 0)
    monkeypatch.setattr(C, "_pg", _fake_pg({}, []))
    problems = []
    C.purge(world, None, problems, [])
    assert live == [other] and problems == []


def test_existing_non_empty_workdir_is_refused(monkeypatch, tmp_path):
    (tmp_path / "keep.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(C, "_fresh_db", lambda: (_ for _ in ()).throw(AssertionError("ストアに触った")))
    assert C.main(["--workdir", str(tmp_path)]) == 2
    assert (tmp_path / "keep.txt").exists()


def test_workdir_holding_only_the_tools_own_corpus_is_accepted_and_others_are_refused(monkeypatch, tmp_path):
    """評価の道具が作業場所の直下に組んだ資料一式だけがあるときは通し、コマンドの引数・ほかの中身・リンクは断る。"""
    src = tmp_path / "src"
    src.mkdir()
    reached = []
    monkeypatch.setattr(C, "_fresh_db", lambda: reached.append(1) or "止める")
    monkeypatch.setitem(sys.modules, "ingest_load_probe", P)
    monkeypatch.setattr(P, "es_kb_indices", lambda: [])
    monkeypatch.setattr(P, "neo4j_world_counts", lambda: {})
    argv = ["--workdir", str(tmp_path), "--corpus", str(src)]
    assert C.main(argv) == 2 and reached == []
    assert C.main(argv, own_corpus=str(src)) == 1 and reached == [1]
    (tmp_path / "keep.txt").write_text("x", encoding="utf-8")
    assert C.main(argv, own_corpus=str(src)) == 2 and reached == [1]
    (tmp_path / "keep.txt").unlink()
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    src.rmdir()
    src.symlink_to(outside)
    assert C.main(["--workdir", str(tmp_path), "--corpus", str(outside)], own_corpus=str(outside)) == 2
    assert C.main(argv, own_corpus=str(src)) == 2 and reached == [1]
    assert outside.exists()


def test_eval_tools_world_names_pass_the_cleanup_name_check():
    """回答と検索の評価が付ける資料フォルダの名前も片付けられ、ほかの名前は断る。"""
    for w in ("ingest-load-0123abcd", "answer-eval-0123abcd", "search-eval-0123abcd"):
        assert P.require_load_world(w) == w
    for w in ("answer-eval-0123abc", "other-eval-0123abcd", "answer-eval-0123abcd/x", "kb"):
        with pytest.raises(ValueError):
            P.require_load_world(w)


def _quiet_stores(monkeypatch):
    monkeypatch.setitem(sys.modules, "ingest_load_probe", P)
    for name, value in (("es_world_indices", []), ("es_delete_world", []), ("neo4j_delete", 0), ("neo4j_count", 0)):
        monkeypatch.setattr(P, name, lambda w, _v=value: _v)


def test_purge_deletes_workdir_only_with_owner_mark_of_that_world(monkeypatch, tmp_path):
    world = "ingest-load-0123abcd"
    _quiet_stores(monkeypatch)
    monkeypatch.setattr(C, "_pg", _fake_pg({}, []))
    for mark in (None, "ingest-load-89abcdef"):
        wd = tmp_path / f"wd-{mark}"
        wd.mkdir()
        (wd / "data.txt").write_text("x", encoding="utf-8")
        if mark:
            (wd / C.OWNER_FILE).write_text(mark, encoding="utf-8")
        problems, touched = [], []
        monkeypatch.setattr(P, "es_delete_world", lambda w: touched.append(w) or [])
        C.purge(world, wd, problems, [])
        assert (wd / "data.txt").exists() and problems and touched == []
    wd = tmp_path / "mine"
    wd.mkdir()
    (wd / C.OWNER_FILE).write_text(world, encoding="utf-8")
    problems = []
    C.purge(world, wd, problems, [])
    assert not wd.exists() and problems == []


def test_db_is_not_dropped_when_loaded_worlds_cannot_be_read(monkeypatch):
    import psycopg
    calls = []

    def pg(db, sql, params=(), autocommit=False):
        calls.append(sql)
        if "pg_database" in sql:
            return [(1,)]
        if "to_regclass" in sql:
            return [("worlds",)]
        if "FROM public.worlds" in sql:
            raise psycopg.OperationalError("権限なし")
        return None
    monkeypatch.setattr(C, "_pg", pg)
    assert "確かめられない" in C._fresh_db()
    _quiet_stores(monkeypatch)
    problems = []
    C.purge("ingest-load-0123abcd", None, problems, [])
    assert problems and not any("DROP DATABASE" in s for s in calls)


def test_missing_worlds_table_counts_as_empty(monkeypatch):
    calls = []

    def pg(db, sql, params=(), autocommit=False):
        calls.append(sql)
        if "pg_database" in sql:
            return [(1,)]
        if "to_regclass" in sql:
            return [(None,)]
        if "worlds" in sql:
            raise AssertionError("表が無いのに読んだ")
        return None
    monkeypatch.setattr(C, "_pg", pg)
    assert C._fresh_db() is None
    assert any("DROP DATABASE" in s for s in calls) and any("CREATE DATABASE" in s for s in calls)


def test_workdir_that_resolves_to_non_empty_dir_is_refused(monkeypatch, tmp_path):
    (tmp_path / "keep.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(C, "_fresh_db", lambda: (_ for _ in ()).throw(AssertionError("ストアに触った")))
    assert C.main(["--workdir", str(tmp_path / "not-yet" / "..")]) == 2
    assert C.main(["--workdir", str(tmp_path / "keep.txt")]) == 2
    assert (tmp_path / "keep.txt").exists()


def test_workdir_inside_another_measurement_is_refused(monkeypatch, tmp_path):
    (tmp_path / C.OWNER_FILE).write_text("ingest-load-89abcdef", encoding="utf-8")
    monkeypatch.setattr(C, "_fresh_db", lambda: (_ for _ in ()).throw(AssertionError("ストアに触った")))
    assert C.main(["--workdir", str(tmp_path / "inner")]) == 2
    assert not (tmp_path / "inner").exists()


def test_purge_keeps_workdir_when_store_cleanup_fails(monkeypatch, tmp_path):
    world = "ingest-load-0123abcd"
    _quiet_stores(monkeypatch)
    monkeypatch.setattr(P, "neo4j_delete", lambda w: (_ for _ in ()).throw(RuntimeError("Neo4j に届かない")))
    monkeypatch.setattr(C, "_pg", _fake_pg({}, []))
    (tmp_path / C.OWNER_FILE).write_text(world, encoding="utf-8")
    (tmp_path / "state.json").write_text("{}", encoding="utf-8")
    problems = []
    C.purge(world, tmp_path, problems, [])
    assert (tmp_path / "state.json").exists() and (tmp_path / C.OWNER_FILE).exists()
    assert any("残しました" in p for p in problems)
