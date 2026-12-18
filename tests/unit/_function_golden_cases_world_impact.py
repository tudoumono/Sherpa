"""`sherpa/ingest/world_neo4j.py::world_impact` の出力の固定のケース（境界は Neo4j のセッションと管理者の除外の設定）。

偽のセッション（`_function_golden_neo4j.GraphSession`）が小さなグラフの指定に問い合わせの引数で答える。
戻り値の item の全欄・`info` の全体・送った問い合わせ（種類・文字列のハッシュ・引数・順）・`sherpa` ロガーの記録・例外の型と文を持つ。
"""
from __future__ import annotations

import copy

import _function_golden as fg
from _function_golden_neo4j import GraphSession, overload_view, path_rules_env

WORLD = "wi"


def _mods():
    from sherpa.ingest import world_neo4j
    return world_neo4j


def targets():
    return [_mods()]


def _n(name, label, path, **kw):
    return {"name": name, "label": label, "path": path, "top": path.split("/", 1)[0], **kw}


def _src(doc, line, rule="r-call"):
    return {"doc_id": doc, "line": line, "via": "call", "rule": rule, "locator": f"L{line}", "evidence_text": f"call at {line}"}


NODES = {
    "s1": _n("billing_core", "Module", "sysA/src/billing_core.py", analyzer="python"),
    "s2": _n("tax_rules", "Module", "sysA/src/tax_rules.py", analyzer="python"),
    "m1": _n("invoice_job", "Batch", "sysA/jobs/invoice_job.sh", analyzer="shell", period="p2", period_place="folder"),
    "m2": _n("report_app", "Module", "sysA/src/ReportApp.java", analyzer="java"),
    "m3": _n("nightly_run", "Batch", "sysA/jobs/nightly_run.sh", analyzer="shell"),
    "m4": _n("deep_tool", "Module", "sysA/tools/deep_tool.py", analyzer="python"),
    "m5": _n("cred_loader", "Module", "sysA/conf/credentials_loader.py", analyzer="python"),
    "m6": _n("legacy_part", "Module", "sysA/old/legacy.py", analyzer="python", status="deprecated"),
    "m7": _n("other_sys", "Module", "sysB/src/other.py", analyzer="python"),
    "m8": _n("hidden_mod", "Module", "sysA/hidden/hidden_mod.py", analyzer="python"),
    "t1": _n("orders", "Table", "sysA/db/schema.sql"),
    "d1": _n("out.dat", "Dataset", "sysA/data/out.dat"),
    "r1": _n("reader_app", "Module", "sysA/src/reader_app.py", analyzer="python"),
    "j1": _n("reader_batch", "Batch", "sysA/jobs/reader_batch.sh", analyzer="shell"),
    "d2": _n("summary.csv", "Dataset", "sysA/data/summary.csv"),
    "r2": _n("far_reader", "Module", "sysA/src/far_reader.py", analyzer="python"),
    "d3": _n("archive.dat", "Dataset", "sysA/data/archive.dat"),
    "r3": _n("archiver", "Module", "sysA/src/archiver.py", analyzer="python"),
    "k1": _n("guide", "Document", "sysA/docs/guide.md"),
}


def _e(src, dst, typ, doc=None, line=None, **kw):
    return {"src": src, "dst": dst, "type": typ, "doc": doc, "line": line, **kw}


EDGES = [
    _e("m1", "s1", "INVOKES", "sysA/jobs/invoice_job.sh", 3, via="exec",
       sources=[_src("sysA/jobs/invoice_job.sh", 3), _src("sysB/notes.txt", 9)], sources_overflow=2),
    _e("m1", "s1", "INVOKES", "sysA/jobs/invoice_job.sh", 3, via="call"),
    _e("m2", "s1", "COPIES", "sysA/src/ReportApp.java", 12, confirm="conditional", assumption=["branch-b"]),
    _e("s1", "m2", "CONTAINS", "sysA/src/billing_core.py", 40),
    _e("s2", "s1", "COPIES", "sysA/src/tax_rules.py", 5, confirm="confirmed"),
    _e("m3", "m1", "INVOKES", "sysA/jobs/nightly_run.sh", 7),
    _e("m3", "m2", "INVOKES", "sysA/jobs/nightly_run.sh", 8),
    _e("m4", "m3", "INVOKES", None, None),
    _e("m5", "m2", "INVOKES", "sysA/conf/credentials_loader.py", 2),
    _e("m6", "s1", "INVOKES", "sysA/old/legacy.py", 1, status="deprecated"),
    _e("m7", "s1", "INVOKES", "sysB/src/other.py", 4),
    _e("m8", "m1", "INVOKES", "sysA/hidden/hidden_mod.py", 6),
    _e("s1", "t1", "ACCESSES", "sysA/src/billing_core.py", 20),
    _e("m1", "s2", "INVOKES", "sysA/jobs/invoice_job.sh", 4),
    _e("s1", "d1", "FLOWS_TO", "sysA/jobs/invoice_job.sh", 10, via="write_file",
       binding_paths=["sysA/jobs/invoice_job.sh"], sources=[_src("sysA/jobs/invoice_job.sh", 10), _src("sysB/other.txt", 3)]),
    _e("d1", "r1", "FLOWS_TO", "sysB/side.txt", 11, via="read_file", binding_paths=["sysA/jobs/reader_batch.sh"],
       sources=[_src("sysB/side.txt", 11)]),
    _e("j1", "r1", "INVOKES", "sysA/jobs/reader_batch.sh", 2),
    _e("r1", "d2", "FLOWS_TO", "sysA/src/reader_app.py", 30, via="write_table"),
    _e("d2", "r2", "FLOWS_TO", "sysA/src/far_reader.py", 5, via="read_table"),
    _e("r2", "d3", "FLOWS_TO", "sysA/src/far_reader.py", 9, via="write_table"),
    _e("d3", "r3", "FLOWS_TO", "sysA/src/archiver.py", 1, via="read_table"),
    _e("k1", "s1", "DOCUMENTS", "sysA/docs/guide.md", 1),
]

BASE = {"nodes": NODES, "edges": EDGES}

# 期の重ね合わせ（最新の時点で使う版の印 `latest` と辺の見え方 `views`）
_K = "kikan"
PERIOD_NODES = {
    "pa24": _n("PGMA", "Module", f"{_K}/2024/src/PGMA.cbl", period="2024", period_place=_K, latest=False),
    "pa26": _n("PGMA", "Module", f"{_K}/2026/src/PGMA.cbl", period="2026", period_place=_K, latest=True, latest_basis="placed"),
    "pb24": _n("PGMB", "Module", f"{_K}/2024/src/PGMB.cbl", period="2024", period_place=_K, latest=False),
    "pb25": _n("PGMB", "Module", f"{_K}/2025/src/PGMB.cbl", period="2025", period_place=_K, latest=True, latest_basis="inherited"),
    "pe24": _n("PGME", "Module", f"{_K}/2024/src/PGME.cbl", period="2024", period_place=_K, latest=True, latest_basis="inherited"),
    "pj24": _n("JOBA", "Batch", f"{_K}/2024/jcl/JOBA.jcl", period="2024", period_place=_K, latest=True, latest_basis="inherited"),
    "pz": _n("CPYZ", "Copybook", "common/copy/CPYZ.cpy"),
}
PERIOD_EDGES = [
    _e("pb25", "pa24", "INVOKES", f"{_K}/2025/src/PGMB.cbl", 4, views=["period"]),
    _e("pb25", "pa26", "INVOKES", f"{_K}/2025/src/PGMB.cbl", 4, views=["latest"], confirm="confirmed", assumption=["latest_view"]),
    _e("pj24", "pa24", "INVOKES", f"{_K}/2024/jcl/JOBA.jcl", 2, views=["period"]),
    _e("pj24", "pa26", "INVOKES", f"{_K}/2024/jcl/JOBA.jcl", 2, views=["latest"], confirm="confirmed", assumption=["latest_view"]),
    _e("pj24", "pb24", "INVOKES", f"{_K}/2024/jcl/JOBA.jcl", 3, views=["period"]),
    _e("pj24", "pb25", "INVOKES", f"{_K}/2024/jcl/JOBA.jcl", 3, views=["latest"], confirm="confirmed", assumption=["latest_view"]),
    _e("pb24", "pa24", "INVOKES", f"{_K}/2024/src/PGMB.cbl", 4, views=["period"]),
    _e("pb24", "pe24", "INVOKES", f"{_K}/2024/src/PGMB.cbl", 5, views=["period"]),
    _e("pb25", "pz", "COPIES", f"{_K}/2025/src/PGMB.cbl", 2, views=["period", "latest"]),
    _e("pb24", "pz", "COPIES", f"{_K}/2024/src/PGMB.cbl", 2, views=["period"]),
]
PERIOD = {"nodes": PERIOD_NODES, "edges": PERIOD_EDGES}


def _spec(**kw):
    spec = copy.deepcopy(BASE)
    spec.update(kw)
    return spec


def _run(spec=None, starts=("s1",), *, rules=(), use_info=True, **kw):
    from sherpa import scope_sel
    wn = _mods()
    kw.setdefault("scope_prefixes", scope_sel.ALL)  # 指定なしは全体（明示）として流す
    session = GraphSession(spec or _spec())
    info = {} if use_info else None
    out: dict = {}
    with path_rules_env(WORLD, list(rules)), fg.LogCapture() as logs:
        try:
            out["items"] = wn.world_impact(session, list(starts), WORLD, info=info, **kw)
        except Exception as e:  # noqa: BLE001
            out["raises"] = {"type": type(e).__name__, "message": str(e),
                             **({"reason": e.reason} if hasattr(e, "reason") else {})}
    if info is not None:
        out["info"] = {k: (overload_view(v) if k in ("overload", "flow_overload") else v) for k, v in info.items()}
    out["queries"] = session.log
    out["logs"] = logs
    return _era_masked(out)


def _era_masked(out):
    """取り込みの環境で変わるスキーマ世代の値を `<ERA>` に置き換える。"""
    import json
    era = _mods().GRAPH_SCHEMA_ERA
    return json.loads(json.dumps(out, ensure_ascii=False).replace(era, "<ERA>"))


def _fault(kind, error, nth=1):
    return [{"kind": kind, "nth": nth, "error": error}]


_EX_SUMMARY = [{"path": "sysA/data/summary.csv", "kind": "exclude", "target_type": "file"}]
_EX = [{"path": "sysA/hidden", "kind": "exclude", "target_type": "folder"}]

CASES = {
    "plain_no_info": lambda tmp: _run(use_info=False),
    "info_only": lambda tmp: _run(),
    "detail": lambda tmp: _run(detail=True),
    "depth_zero": lambda tmp: _run(depth=0, detail=True),
    "depth_one_probe": lambda tmp: _run(depth=1, detail=True),
    "depth_two_probe": lambda tmp: _run(depth=2, detail=True),
    "depth_two_no_info": lambda tmp: _run(depth=2, use_info=False),
    "two_starts_reach_each_other": lambda tmp: _run(starts=("s1", "s2"), detail=True),
    "start_unknown_and_known": lambda tmp: _run(starts=("zz", "s2"), detail=True),
    "start_empty": lambda tmp: _run(starts=(), detail=True, flow_depth=2),
    "start_leaf_no_frontier": lambda tmp: _run(starts=("m4",), detail=True, flow_depth=1),
    "scope_sysA": lambda tmp: _run(scope_prefixes=["sysA"], detail=True),
    "scope_jobs_only": lambda tmp: _run(scope_prefixes=["sysA/jobs", "sysA/src"], detail=True),
    "include_deprecated": lambda tmp: _run(include_deprecated=True, detail=True),
    "exclude_folder": lambda tmp: _run(rules=_EX, detail=True, flow_depth=2),
    "exclude_start": lambda tmp: _run(rules=[{"path": "sysA/src/billing_core.py", "kind": "exclude", "target_type": "file"}],
                                      detail=True),
    "flow_one": lambda tmp: _run(flow_depth=1, detail=True),
    "flow_two": lambda tmp: _run(flow_depth=2, detail=True),
    "flow_three": lambda tmp: _run(flow_depth=3, detail=True),
    "flow_three_scope": lambda tmp: _run(flow_depth=3, detail=True, scope_prefixes=["sysA"]),
    "flow_three_no_detail": lambda tmp: _run(flow_depth=3),
    "flow_three_no_info": lambda tmp: _run(flow_depth=3, use_info=False, detail=True),
    "flow_deep_complete": lambda tmp: _run(flow_depth=6, detail=True, depth=3),
    "flow_depth_one_struct_one": lambda tmp: _run(flow_depth=1, depth=1, detail=True),
    "expand_timeout_first": lambda tmp: _run(_spec(faults=_fault("expand_struct", "timeout")), detail=True, flow_depth=2),
    "expand_rows_second": lambda tmp: _run(_spec(faults=_fault("expand_struct", "rows", 2)), detail=True, flow_depth=2),
    "expand_rows_second_no_info": lambda tmp: _run(_spec(faults=_fault("expand_struct", "rows", 2)), use_info=False),
    "expand_internal_error": lambda tmp: _run(_spec(faults=_fault("expand_struct", "internal", 2))),
    "expand_split_when_wide": lambda tmp: _run(_spec(faults=[{"kind": "expand_struct", "min_frontier": 2, "error": "rows"}]),
                                               detail=True),
    "expand_partial_chunk_overload": lambda tmp: _run(_spec(faults=[{"kind": "expand_struct", "frontier_has": "m2", "error": "rows"}]),
                                                      detail=True, flow_depth=2),
    "expand_partial_chunk_overload_no_info": lambda tmp: _run(
        _spec(faults=[{"kind": "expand_struct", "frontier_has": "m2", "error": "rows"}]), use_info=False),
    "start_timeout": lambda tmp: _run(_spec(faults=_fault("start", "timeout"))),
    "probe_timeout": lambda tmp: _run(_spec(faults=_fault("probe_struct", "timeout")), depth=1, flow_depth=1),
    "probe_rows": lambda tmp: _run(_spec(faults=_fault("probe_struct", "rows")), depth=2),
    "flow_expand_timeout": lambda tmp: _run(_spec(faults=_fault("expand_flow", "timeout")), flow_depth=3, detail=True),
    "flow_expand_second_rows": lambda tmp: _run(_spec(faults=_fault("expand_flow", "rows", 2)), flow_depth=3, detail=True),
    "flow_struct_in_timeout": lambda tmp: _run(_spec(faults=_fault("expand_struct", "timeout", 2)), depth=1, flow_depth=3,
                                               detail=True),
    "flow_expand_timeout_no_info": lambda tmp: _run(_spec(faults=_fault("expand_flow", "timeout")), flow_depth=3,
                                                    use_info=False),
    "flow_probe_timeout": lambda tmp: _run(_spec(faults=_fault("probe_flow", "timeout")), flow_depth=1),
    "flow_probe_struct": lambda tmp: _run(depth=1, flow_depth=2, rules=_EX_SUMMARY),
    "flow_probe_struct_rows": lambda tmp: _run(_spec(faults=_fault("probe_struct", "rows", 2)), depth=1, flow_depth=2,
                                               rules=_EX_SUMMARY),
    "flow_after_struct_overload": lambda tmp: _run(_spec(faults=_fault("expand_struct", "timeout", 2)), flow_depth=3),
    "era_old": lambda tmp: _run(_spec(era="old"), flow_depth=1),
    "era_old_with_overload_no_info": lambda tmp: _run(_spec(era="old", faults=_fault("expand_struct", "timeout")),
                                                      use_info=False),
    "era_old_with_overload_info": lambda tmp: _run(_spec(era="old", faults=_fault("expand_struct", "timeout"))),
    "era_probe_error": lambda tmp: _run(_spec(faults=_fault("era", "internal"))),
    "era_empty_graph": lambda tmp: _run(_spec(era="empty"), detail=True),
    "period_latest_view": lambda tmp: _run(copy.deepcopy(PERIOD), starts=("pa26",), detail=True),
    "period_mixed_starts_drop_superseded": lambda tmp: _run(copy.deepcopy(PERIOD), starts=("pa24", "pa26")),
    "period_superseded_start_period_view": lambda tmp: _run(copy.deepcopy(PERIOD), starts=("pa24",)),
    "period_inherited_leaf_latest": lambda tmp: _run(copy.deepcopy(PERIOD), starts=("pe24",)),
    "period_unmarked_start_latest_view": lambda tmp: _run({**copy.deepcopy(PERIOD), "generation_of_marks": "pz-1"}, starts=("pz",)),
    "period_unmarked_world_no_view": lambda tmp: _run(_spec(generation_of_marks="base-1"), starts=("s1",)),
    "period_marks_check_cut_no_view_with_note": lambda tmp: _run(
        {**copy.deepcopy(PERIOD), "generation_of_marks": "pz-cut", "faults": _fault("marks", "timeout")}, starts=("pz",)),
}
