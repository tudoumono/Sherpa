"""全体の取り込みの段の順: 新しいものを全部、公開の前に作り、最後の短い窓で確かめを 1 回してから続けて公開する。
窓の前で失敗しても公開中（派生・グラフの世代・台帳・ES の別名・`last_sig`）は前の断面のまま、窓の途中で落ちても次の回が最後まで入れる。
設計: docs/design/data.md「全体の取り込みの段の順と公開の窓」
"""
from __future__ import annotations

import contextlib
from pathlib import Path

import pytest

from sherpa import corpus_docs, es_publish, reconcile, store, worlds
from sherpa.es import build as es_build, doc_replace, partial
from sherpa.ingest import background, es_reflect, importance, replace_guard, resolve_settings, scan_pdf_ocr_status, world_neo4j
from sherpa.ingest.derived import build as derived_build, ocr_routes, publish, sigs
from sherpa.ingest.runs import es_step, full_run, graph_reflect
from sherpa.ingest.world_neo4j_write import GraphDraft
from sherpa.store import replace_rows
from tests._replace_row import offline_row, use_offline_rows

W = "w"
OLD, NEW = "sig1", "sig2"


class _World:
    """公開中の 5 つ（派生・グラフ・台帳・ES・`last_sig`）を覚える偽の外部と、段ごとの失敗の差し込み口。"""

    def __init__(self, root: Path):
        self.root = root
        self.graph = "g-old"
        self.shown, self.draft = "ledger-old", None
        self.alias, self.es_sig = "idx-old", OLD
        self.last_sig = OLD
        self.n = 0
        self.fail: dict = {}
        self.seen: dict = {}
        self.discarded: list = []
        self.staged_rows: list = []
        self.events: list = []

    def public(self) -> dict:
        md = worlds.derived_dir(W) / "md"
        return {"derived": (md / "a.docx.md").read_text(encoding="utf-8"),
                "derived_sig": (md / ".world_sig").read_text(encoding="utf-8").strip(),
                "graph": self.graph, "ledger": self.shown, "es": self.alias, "last_sig": self.last_sig}

    def old(self) -> dict:
        return {"derived": "old", "derived_sig": OLD, "graph": "g-old", "ledger": "ledger-old", "es": "idx-old",
                "last_sig": OLD}

    def staging_left(self) -> list:
        return sorted(p.name for p in worlds.derived_dir(W).iterdir() if p.name.endswith(".staging"))

    def _raise(self, key: str):
        err = self.fail.pop(key, None)
        if err is not None:
            raise err


@pytest.fixture
def h(tmp_path, monkeypatch):
    use_offline_rows(monkeypatch)
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    wd = tmp_path / "src"
    wd.mkdir()
    (wd / "a.docx").write_bytes(b"x")
    monkeypatch.setattr(worlds, "world_dir", lambda world: str(wd))
    h = _World(tmp_path)
    for layer in ("md", "rag", "ir"):
        (worlds.derived_dir(W) / layer).mkdir(parents=True)
    (worlds.derived_dir(W) / "md" / "a.docx.md").write_text("old", encoding="utf-8")
    (worlds.derived_dir(W) / "md" / ".world_sig").write_text(OLD + "\n", encoding="utf-8")
    _stub_store(monkeypatch, h)
    _stub_derived(monkeypatch, h)
    _stub_graph(monkeypatch, h)
    _stub_ledger(monkeypatch, h)
    _stub_es(monkeypatch, h)
    return h


def _stub_store(monkeypatch, h):
    @contextlib.contextmanager
    def _lock(world):
        yield
    monkeypatch.setattr(store, "world_lock", _lock)
    monkeypatch.setattr(full_run, "world_state", lambda world, progress=None: (NEW, {"a.docx": [1, 2, 3]}))
    monkeypatch.setattr(store, "set_world_sig", lambda world, sig, *a, **k: setattr(h, "last_sig", sig))
    monkeypatch.setattr(store, "start_ingest_run", lambda world, **kw: {"id": 1})
    monkeypatch.setattr(store, "finish_ingest_run", lambda run_id, **kw: {"id": run_id, **kw})
    monkeypatch.setattr(store, "downgrade_orphaned_extracting_runs", lambda world=None: [])
    monkeypatch.setattr(store, "update_ingest_run_progress", lambda run_id, progress: None)
    monkeypatch.setattr(store, "set_scan_report", lambda world, report: None)

    def _confirm(run_id, world, *, status, sig=None, **kw):
        if sig is not None:
            h.last_sig = sig
        return {"id": run_id, "status": status}
    monkeypatch.setattr(store, "finish_ingest_run_and_confirm_world", _confirm)
    monkeypatch.setattr(corpus_docs, "scan_report", lambda world, expected_rels=None: {"document_count": 1})
    monkeypatch.setattr(reconcile, "reconcile_derivatives", lambda reflect=True: None)
    monkeypatch.setattr(scan_pdf_ocr_status, "settle", lambda world: None)


def _stub_derived(monkeypatch, h):
    """派生の作り直しは、ステージングに新しい写しを置くだけの偽物（公開は本物の改名）。"""
    monkeypatch.setattr(ocr_routes, "ocr_enabled", lambda: False)

    def _into_staging(wd, derived, **kw):
        h._raise("derived_build")
        if h.fail.pop("derived_error", None):
            return {"error": "derived_setup_failed:OSError"}
        root = Path(derived).parent
        for layer in ("md", "rag", "ir"):
            (root / (layer + ".staging")).mkdir(exist_ok=True)
        (root / "md.staging" / "a.docx.md").write_text("new", encoding="utf-8")
        (root / "rag.staging" / "a.docx.rag.md").write_text("new", encoding="utf-8")
        return {"converted": 1, "failed": 0, "unsupported": 0, "by_ext": {}}
    monkeypatch.setattr(derived_build, "_build_derived_into_staging", _into_staging)
    real_publish, real_drop = publish.publish_staged, publish.drop_retired

    def _publish(derived, rep, **kw):
        real_publish(derived, rep, **kw)
        h.events.append("derived")

    def _drop(derived, **kw):
        h.events.append("tidy_derived")
        h._raise("derived_tidy")
        real_drop(derived, **kw)
    monkeypatch.setattr(publish, "publish_staged", _publish)
    monkeypatch.setattr(publish, "drop_retired", _drop)


def _read_seen(h, key: str) -> None:
    """その段が読んだ派生の写し（公開前の新しい写しを読めているか）を控える。"""
    p = worlds.derived_md_dir(W) / "a.docx.md"
    h.seen[key] = p.read_text(encoding="utf-8") if p.is_file() else None


def _stub_graph(monkeypatch, h):
    def _build_graph(world):
        _read_seen(h, "graph")
        h._raise("graph_build")
        if h.fail.pop("graph_blocked", None):
            return [], [], [{"doc": "a.cbl", "action": "blocked", "reason": "unreadable"}]
        return [], [], []

    def _write(nodes, edges, world, uri, user, pw, plugin_failures=None, unparsed_sources=None, build_report=None):
        h._raise("graph_write")
        h.n += 1
        return GraphDraft(world, f"g-{h.n}", h.graph, 0, 0, (0, 0))

    def _switch(draft, uri, user, pw, *, row, tidy=True):
        h._raise("graph_switch")
        h.graph = draft.generation
        h.events.append("graph")
        return draft.loaded

    def _drop_old(world, uri, user, pw, *, row):
        h.events.append("tidy_graph")
        h._raise("graph_tidy")

    def _load(nodes, edges, world, uri, user, pw, plugin_failures=None, unparsed_sources=None, build_report=None, *, row):
        return _switch(_write(nodes, edges, world, uri, user, pw), uri, user, pw, row=row)
    monkeypatch.setattr(graph_reflect, "build_world_graph", _build_graph)
    monkeypatch.setattr(world_neo4j, "_env", lambda: {"uri": "bolt://x", "user": "u", "pw": "p"})
    monkeypatch.setattr(world_neo4j, "write_world", _write)
    monkeypatch.setattr(world_neo4j, "switch_world", _switch)
    monkeypatch.setattr(world_neo4j, "drop_old_generations", _drop_old)
    monkeypatch.setattr(world_neo4j, "load_world", _load)


def _stub_ledger(monkeypatch, h):
    def _docs(world, **kw):
        _read_seen(h, "ledger")
        return [{"name": "a.docx", "doctype": "設計書", "branch": "office", "top_scope": None,
                 "md_path": str(worlds.derived_md_dir(W) / "a.docx.md")}]

    def _stage(world, rows, names, *, row):
        h._raise("ledger_draft")
        h.staged_rows = rows
        h.draft = f"ledger-{h.n + 1}"
        return len(rows)

    def _switch(world, *, row):
        h._raise("ledger_switch")
        h.shown = h.draft
        h.events.append("ledger")

    def _purge(world, *, row, keep_draft):
        if not keep_draft:
            h.events.append("tidy_ledger")
    monkeypatch.setattr(corpus_docs, "world_documents", _docs)
    monkeypatch.setattr(importance, "resolve_for_world", lambda world, **kw: {})
    monkeypatch.setattr(store, "stage_ledger", _stage)
    monkeypatch.setattr(store, "switch_ledger", _switch)
    monkeypatch.setattr(store, "purge_stale_ledger", _purge)


def _stub_es(monkeypatch, h):
    def _build_world(world, *, content_sig, progress=None, row):
        _read_seen(h, "es")
        h._raise("es_build")
        if h.fail.pop("es_error", None):
            return {"available": True, "indexed": 0, "chunks": 0, "error": "bulk_failed", "update": {"mode": "full"}}, None
        new = f"idx-{h.n}"

        def _finish():
            h._raise("es_swap")
            h.alias, h.es_sig = new, content_sig
            h.events.append("es")
            return {"available": True, "indexed": 1, "chunks": 1, "update": {"mode": "full"}}
        return None, es_build.Held(world, new, _finish)
    monkeypatch.setattr(partial, "build_world", _build_world)
    def _discard(world):
        h.discarded.append(es_build.indices._building.pop(world, None))
    monkeypatch.setattr(es_publish, "discard_building", _discard)
    monkeypatch.setattr(es_build, "_discard_building", _discard)
    monkeypatch.setattr(es_step, "_fill_missing_vectors_step", lambda world, ingest_no: None)
    monkeypatch.setattr(es_reflect, "confirm_es_markers", lambda world: None)


def _new(h) -> dict:
    return {"derived": "new", "derived_sig": NEW, "graph": f"g-{h.n}", "ledger": f"ledger-{h.n}", "es": f"idx-{h.n}",
            "last_sig": NEW}


def test_success_publishes_everything_and_downstream_reads_the_unpublished_copy(h):
    res = full_run.run(W)
    assert res["status"].startswith("auto_published")
    assert h.public() == _new(h)
    assert h.seen == {"graph": "new", "ledger": "new", "es": "new"}   # 公開前の新しい写しを読んで作った
    assert h.staged_rows[0]["md_path"] == str(worlds.derived_dir(W) / "md" / "a.docx.md")   # 台帳には公開後の場所を残す
    assert h.staging_left() == []


@pytest.mark.parametrize("stage,err", [
    ("derived_error", True),
    ("graph_blocked", True),
    ("graph_write", RuntimeError("neo4j down")),
    ("es_build", background.StopRequested()),
])
def test_failure_before_the_window_keeps_the_published_snapshot(h, stage, err):
    h.fail[stage] = err
    res = full_run.run(W)
    assert res["status"] == "failed"
    assert h.public() == h.old()
    assert h.staging_left() == []


def test_ledger_draft_failure_before_the_window_keeps_the_published_snapshot(h):
    h.fail["ledger_draft"] = RuntimeError("pg down")
    with pytest.raises(RuntimeError, match="pg down"):
        full_run.run(W)
    assert h.public() == h.old()
    assert h.staging_left() == []


def test_es_build_stop_discards_the_built_graph_and_index_are_not_published(h):
    """ES を作り終える前に止まったら、書いたグラフの世代は切り替えない。"""
    h.fail["es_build"] = background.StopRequested()
    full_run.run(W)
    assert h.graph == "g-old" and h.alias == "idx-old"


def test_source_change_at_the_window_publishes_nothing_and_discards_what_was_built(h, monkeypatch):
    def _changed(row):
        raise replace_rows.SourceChanged("原本が変わりました: world=w")
    monkeypatch.setattr(replace_guard, "window_check", _changed, raising=False)
    with pytest.raises(replace_rows.SourceChanged):
        full_run.run(W)
    assert h.public() == h.old()
    assert h.staging_left() == []
    assert h.discarded == [f"idx-{h.n}"]


@pytest.mark.parametrize("stage", ["graph_switch", "ledger_switch"])
def test_failure_inside_the_window_is_finished_by_the_next_run(h, stage):
    h.fail[stage] = RuntimeError("down")
    with contextlib.suppress(RuntimeError):
        res = full_run.run(W)
        assert res["status"] == "failed"
    assert h.last_sig == ""             # 窓に入った後は、そろうまで OCR の反映も前回の署名も使わせない
    res = full_run.run(W)
    assert res["status"].startswith("auto_published")
    assert h.public() == _new(h)


def test_es_swap_failure_inside_the_window_keeps_the_row_and_is_finished_by_the_next_run(h):
    h.fail["es_swap"] = RuntimeError("alias down")
    res = full_run.run(W)
    assert any(f.get("reason", "").startswith("es_index_failed") for f in res["flags"])
    assert h.alias == "idx-old"
    res = full_run.run(W)
    assert h.public() == _new(h)


def test_es_build_error_stays_best_effort_and_the_row_is_kept_for_es(h, monkeypatch):
    """ES を作った結果が失敗（例外でない）なら今までどおり取り込みは続け、ES だけ前のまま・行の `es` を「失敗」で残す。"""
    row = offline_row(W)
    monkeypatch.setattr(replace_rows, "read_row_for_run", lambda world, run_id, **kw: row)
    monkeypatch.setattr(replace_rows, "lock_held", lambda r: True)
    h.fail["es_error"] = True
    res = full_run.run(W, run_id=1)
    assert res["status"] == "auto_published_with_flags"
    assert {k: v for k, v in h.public().items() if k != "es"} == {k: v for k, v in _new(h).items() if k != "es"}
    assert h.alias == "idx-old"
    assert "failed:es" in row._offline


def test_reflect_false_publishes_derived_and_ledger_without_confirming_the_sig(h):
    res = full_run.run(W, reflect=False)
    assert res["status"] == "extracting"
    assert h.public() == {**h.old(), "derived": "new", "derived_sig": NEW, "ledger": "ledger-1", "last_sig": ""}
    assert h.staging_left() == []


def test_window_check_verifies_once_and_marks_the_items_checked(monkeypatch):
    calls = []
    row = replace_rows.attach_check(replace_rows.row_for_test(world=W), lambda cur, item: calls.append(item))
    monkeypatch.setattr(replace_rows, "check_or_note", lambda row, cur, item: row._check(cur, item))
    replace_guard.window_check(row)
    for item in ("ir", "rag", "md", "graph", "ledger", "es"):
        replace_rows.gate(row, item)
    assert calls == [None]


def test_staged_reading_points_the_layers_at_the_staging_and_maps_paths_back(tmp_path, monkeypatch):
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path))
    root = worlds.derived_dir(W)
    with worlds.reading_staged_derived(W):
        assert (worlds.derived_md_dir(W), worlds.derived_rag_dir(W), worlds.derived_ir_dir(W)) == (
            root / "md.staging", root / "rag.staging", root / "ir.staging")
        assert worlds.derived_md_dir("other") == worlds.derived_dir("other") / "md"
        staged = str(worlds.derived_rag_dir(W) / "d" / "a.docx.rag.md")
    assert worlds.derived_md_dir(W) == root / "md"
    assert worlds.published_derived_path(W, staged) == str(root / "rag" / "d" / "a.docx.rag.md")
    assert worlds.published_derived_path(W, str(root / "md" / "a.md")) == str(root / "md" / "a.md")


@pytest.mark.parametrize("items,old,dropped", [
    ({t: "pending" for t in replace_rows.ITEMS_ALL}, {}, True),
    ({**{t: "pending" for t in replace_rows.ITEMS_ALL}, "archives": "cleaned"}, {}, True),
    ({**{t: "pending" for t in replace_rows.ITEMS_ALL}, "md": "cleaned"}, {}, False),
    ({**{t: "pending" for t in replace_rows.ITEMS_ALL}, "graph": "swapped"}, {"graph": ["g-old"]}, False),
    ({**{t: "pending" for t in replace_rows.ITEMS_ALL}, "archives": "failed"}, {}, False),
    ({t: "pending" for t in replace_rows.ITEMS_ALL}, {"md": ["x.retired"]}, False),
])
def test_unpublished_check_releases_only_a_row_with_nothing_swapped(monkeypatch, items, old, dropped):
    """窓の前に終えた回の行は、窓の前に済ませるアーカイブの展開のほかに何も入れ替えておらず古いものの控えも無いときだけ消す（OCR の反映の回を止めない）。"""
    row = replace_rows.row_for_test(world=W, source_state="fixed", items=items, old_things=old)
    monkeypatch.setattr(replace_rows, "read_row", lambda row_id: row)
    assert (replace_guard.unpublished_check(row) is not None) is dropped


def test_ocr_enqueue_failure_in_the_window_reaches_the_run_flags(h, monkeypatch):
    """窓の最後で OCR の作り直しを積めなかったら、回の flags に警告が載る（成功のまま見せない）。"""
    from sherpa.ingest.runs import ocr_catchup
    monkeypatch.setattr(ocr_routes, "ocr_enabled", lambda: True)
    monkeypatch.setattr(ocr_routes, "ocr_route_refresh_needed", lambda d: False)
    monkeypatch.setattr(ocr_routes, "_write_ocr_routes", lambda ir, rag: {})
    monkeypatch.setattr(ocr_catchup, "_enqueue_ocr_refresh", lambda world, sig, **kw: False)
    res = full_run.run(W)
    assert res["status"] == "auto_published_with_flags"
    assert "office_md:ocr_enqueue_failed" in [f.get("reason") for f in res["flags"]]


def test_the_window_switches_everything_before_tidying_the_old_things(h):
    """窓の中は切り替えだけ。派生の退避・グラフの古い世代・台帳の古い番号は、ES の別名を付け替えた後に消す。"""
    full_run.run(W)
    assert h.events == ["derived", "graph", "ledger", "es", "tidy_derived", "tidy_graph", "tidy_ledger"]
    assert not (worlds.derived_dir(W) / "md.retired").exists()


def test_a_failed_tidy_leaves_the_old_things_for_the_next_run_to_remove(h, monkeypatch):
    """後片付けで落ちても公開は済んでいる。残った派生の退避とグラフの古い世代は、行が控えた名前から次の回の受け継ぎが消す。"""
    from sherpa.ingest import swap_resume, world_neo4j_write
    h.fail["derived_tidy"] = RuntimeError("disk")
    h.fail["graph_tidy"] = RuntimeError("neo4j down")
    res = full_run.run(W)
    assert res["status"].startswith("auto_published") and h.public() == _new(h)
    assert (worlds.derived_dir(W) / "md.retired").is_dir()

    dropped = []
    monkeypatch.setattr(swap_resume, "done", lambda row, item: True)
    monkeypatch.setattr(world_neo4j_write, "drop_inactive", lambda world: dropped.append(world))
    row = offline_row(W)
    assert all(swap_resume.skip(row, item) for item in ("ir", "rag", "md", "graph"))
    assert not (worlds.derived_dir(W) / "md.retired").exists() and dropped == [W]
