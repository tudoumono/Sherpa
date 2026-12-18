"""`sherpa/graph_tools.py::_impact` の出力の固定のケース（境界は Neo4j のセッション・時計・出力先のフォルダ・管理者の優先と除外の設定）。

偽のセッションは `world_impact` のケースと同じ（`_function_golden_neo4j.GraphSession`）。1 ケースは呼び出しの列で、
呼び出しごとの戻り値の全体（鍵の並びが出る形）と、その間に送った問い合わせ・書き出したファイルの中身と場所・`sherpa` ロガーの記録を持つ。
続きの印は呼び出しの結果（`generation`・`transfer.next_offset`）だけで渡し、出力先は引数で渡す。
"""
from __future__ import annotations

import copy
import json
import os

import _function_golden as fg
from _function_golden_cases_world_impact import BASE, PERIOD, _e, _era_masked, _n, _src
from _function_golden_neo4j import GraphSession, path_rules_env


def _mods():
    from sherpa import graph_tools, path_rules
    return graph_tools, path_rules


def targets():
    from sherpa.ingest import world_neo4j
    return [_mods()[0], world_neo4j]


_U = [{"name": "billing_core", "line": 3, "reason": "not_found", "kind": "call", "via": "call"},
      {"name": "other.billing_core", "line": 8, "reason": "ambiguous", "kind": "call", "via": "call", "candidates": ["a", "b"]}]

DOCS = [{"cid": f"doc{i}", "name": f"manual_{i}", "path": f"sysA/docs/manual_{i:02d}.md", "tcid": ("s1", "m1", "m2", "s3")[i % 4],
         "tname": "t", "tpath": "sysA/src/x.py", "via": ("mention", "link")[i % 2], "line": i} for i in range(25)]

EXTRA = {
    "docs": DOCS[:5],
    "unresolved": {"stored": True, "node_total": 52, "ov_total": 3,
                   "head": [{"path": "sysA/src/caller.py", "u": json.dumps(_U, ensure_ascii=False)},
                            {"path": "sysA/hidden/caller2.py", "u": json.dumps(_U[:1], ensure_ascii=False)},
                            {"path": "sysA/docs/notes.md", "u": json.dumps(_U[:1], ensure_ascii=False)},
                            {"path": "sysB/src/caller3.py", "u": json.dumps(_U[1:], ensure_ascii=False)}]},
    "plugin_failures": [{"plugin": "fw-web", "files": 2, "why": "parse"}],
    "unparsed": {"syntax": 2, "size_exceeded": 1},
}


def _spec(**kw):
    spec = copy.deepcopy(BASE)
    spec.update(copy.deepcopy(EXTRA))
    spec.update(kw)
    return spec


def _big_spec(kind: str) -> dict:
    """影響先 1 件だけで大きい（根拠・経路・名前の長さで、軽くする段が変わる）グラフ。"""
    nodes = {"h0": _n("big_start", "Module", "sysC/src/big_start.py")}
    edges = []
    if kind == "sources":
        nodes["h1"] = _n("big_user", "Module", "sysC/src/big_user.py")
        srcs = [{**_src("sysC/src/big_user.py", i), "evidence_text": "x" * 300} for i in range(10)]
        edges.append(_e("h1", "h0", "INVOKES", "sysC/src/big_user.py", 1, sources=srcs))
    elif kind == "route":
        prev = "h0"
        for i in range(1, 9):
            nodes[f"h{i}"] = _n(f"chain_step_{i}_" + "n" * 60, "Module", f"sysC/src/step_{i}_" + "p" * 60 + ".py")
            edges.append(_e(f"h{i}", prev, "INVOKES", nodes[f"h{i}"]["path"], i))
            prev = f"h{i}"
    elif kind in ("assumption", "assumption_long"):
        long = kind == "assumption_long"
        nodes["h1"] = _n("cond_user" + "w" * (2000 if long else 0), "Module", "sysC/src/cond_user.py")
        edges.append(_e("h1", "h0", "INVOKES", "sysC/src/cond_user.py", 1, confirm="conditional",
                        assumption=[f"cond-{i:03d}-" + "a" * 20 for i in range(60 if long else 150)]))
    else:
        nodes["h1"] = _n("very_long_name_" + "z" * 900, "Module", "sysC/src/" + "q" * 600 + ".py")
        edges.append(_e("h1", "h0", "INVOKES", "sysC/src/big_user.py", 1))
    return {"nodes": nodes, "edges": edges, "generations": ["g1"]}


class _Clock:
    """`time.monotonic` を差し替える時計（`advance` で進める）。"""

    def __init__(self):
        self.now = 5000.0

    def __call__(self):
        return self.now


def _files(root):
    out = {}
    if root is None or not os.path.isdir(root):
        return out
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for d in dirnames:
            full = os.path.join(dirpath, d)
            if os.path.islink(full):
                out[os.path.relpath(full, root)] = "<symlink>"
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            with open(full, encoding="utf-8") as f:
                out[os.path.relpath(full, root)] = f.read()
    return out


def _run(tmp, world, spec, calls, *, rules=(), sp=None, code_only=False, with_documents=True, out="work",
         symlink=False):
    """`calls`（引数の差分の列・関数なら前の結果から引数を作る）を順に呼ぶ。"""
    import time
    from sherpa import scope_sel
    gt, path_rules = _mods()
    sp = scope_sel.ALL if sp is None else sp  # 指定なしは全体（明示）として流す
    session = GraphSession(spec)
    out_dir = None
    if out:
        out_dir = tmp / out
        out_dir.mkdir()
        if symlink:
            (tmp / "elsewhere").mkdir()
            os.symlink(tmp / "elsewhere", out_dir / "graph_impact")
    clock = _Clock()
    saved_clock = time.monotonic
    steps = []
    with path_rules_env(world, list(rules)), fg.LogCapture() as logs:
        token = gt._RULES.set(path_rules.rules_for(world))
        time.monotonic = clock
        try:
            prev = None
            for call in calls:
                if callable(call):
                    call = call(prev)
                    if call is None:
                        break
                call = dict(call)
                clock.now += call.pop("advance", 0)
                kw = {"canonical_id": "s1", "depth": 5, "limit": 50, "evidence_limit": 3, "flow_depth": 3, **call}
                start = len(session.log)
                step: dict = {"args": kw}
                try:
                    prev = gt._impact(session, world, sp, code_only, with_documents, out_dir, **kw)
                    step["result"] = prev
                except Exception as e:  # noqa: BLE001
                    prev = None
                    step["raises"] = {"type": type(e).__name__, "message": str(e)}
                step["queries"] = session.log[start:]
                step["bytes"] = gt.json_bytes(prev) if prev is not None else None
                steps.append(step)
        finally:
            time.monotonic = saved_clock
            gt._RULES.reset(token)
    return _era_masked({"steps": steps, "files": _files(out_dir), "elsewhere": _files(tmp / "elsewhere") if symlink else None,
                        "logs": logs})


def _next(part, **extra):
    """前の結果の続きを取る呼び出し（続きが無ければ止める）。"""
    def make(prev):
        if not prev or "transfer" not in prev or prev["transfer"]["next_offset"] is None:
            return None
        return {"part": part, "offset": prev["transfer"]["next_offset"], "generation": prev["generation"], **extra}
    return make


def _next_memory(part, **extra):
    def make(prev):
        if not prev or "transfer" not in prev or prev["transfer"]["next_offset"] is None:
            return None
        return {"part": part, "offset": prev["transfer"]["next_offset"], **extra}
    return make


def _to_end(first, part, n=12, memory=False, **extra):
    step = _next_memory if memory else _next
    return [first] + [step(part, **extra) for _ in range(n)]


def _fault(kind, error, nth=1):
    return [{"kind": kind, "nth": nth, "error": error}]


_BIG_ROUTE = {"canonical_id": "h0", "depth": 8, "limit": 1, "page_bytes": 1100, "flow_depth": 0}
_EX = [{"path": "sysA/hidden", "kind": "exclude", "target_type": "folder"}]
_PRI = [{"path": "sysB/src", "kind": "priority", "target_type": "folder", "outside_scope": True}]


def _case(world, spec=None, calls=({},), **kw):
    return lambda tmp: _run(tmp, world, spec if spec is not None else _spec(), list(calls), **kw)


CASES = {
    "first_page_both_layers": _case("g-a"),
    "first_page_light": _case("g-b", calls=[{"evidence_limit": 0}]),
    "first_page_flow0": _case("g-c", calls=[{"flow_depth": 0}]),
    "first_page_code_layer": _case("g-d", code_only=True, with_documents=False),
    "first_page_no_documents": _case("g-e", with_documents=False),
    "first_page_scope_sysA": _case("g-f", sp=["sysA"]),
    "first_page_excluded_folder": _case("g-g", rules=_EX),
    "first_page_priority_rule": _case("g-h", rules=_PRI, sp=["sysA"]),
    "page_512": _case("g-i", calls=[{"page_bytes": 512}]),
    "page_4096": _case("g-j", calls=[{"page_bytes": 4096}]),
    "page_4096_light_limit3": _case("g-k", calls=[{"page_bytes": 4096, "evidence_limit": 0, "limit": 3}]),
    "page_1500_many_docs": _case("g-l", _spec(docs=DOCS), calls=[{"page_bytes": 1500, "evidence_limit": 0}]),
    "page_12000_many_docs": _case("g-m", _spec(docs=DOCS), calls=[{"evidence_limit": 0, "limit": 2}]),
    "page_3000_many_docs_ev3": _case("g-m2", _spec(docs=DOCS), calls=[{"page_bytes": 3000}]),
    "impact_to_end_token": _case("g-n", calls=_to_end({"limit": 2, "evidence_limit": 0}, "impact", limit=2, evidence_limit=0)),
    "impact_to_end_memory": _case("g-o", calls=_to_end({"limit": 2}, "impact", memory=True, limit=2)),
    "impact_to_end_small_pages": _case("g-p", calls=_to_end({"page_bytes": 900}, "impact", page_bytes=900)),
    "flow_to_end": _case("g-q", calls=_to_end({"part": "flow", "limit": 2}, "flow", limit=2)),
    "docs_to_end": _case("g-r", _spec(docs=DOCS), calls=_to_end({"part": "related_documents", "limit": 7}, "related_documents",
                                                               limit=7)),
    "docs_part_without_documents": _case("g-s", calls=[{"part": "related_documents"}], with_documents=False),
    "flow_part_first": _case("g-t", calls=[{"part": "flow", "evidence_limit": 0}]),
    "offset_beyond_total": _case("g-u", calls=[{}, lambda prev: {"offset": 99, "generation": prev["generation"]}]),
    "offset_equal_total": _case("g-u2", calls=[{"part": "flow"}, lambda prev: {"part": "flow", "offset": prev["transfer"]["total"],
                                                                               "generation": prev["generation"]}]),
    "page_expired": _case("g-v", calls=[{"limit": 2}, {"offset": 2, "limit": 2, "advance": 1801}]),
    "page_memory_fresh": _case("g-v2", calls=[{"limit": 2}, {"offset": 2, "limit": 2, "advance": 1799}]),
    "page_without_memory": _case("g-w", calls=[{"offset": 2}]),
    "page_mismatch_mark": _case("g-x", calls=[{"limit": 2}, lambda prev: {"canonical_id": "s2", "offset": 2,
                                                                        "generation": prev["generation"]}]),
    "page_token_offset0": _case("g-x2", calls=[{"limit": 2}, lambda prev: {"limit": 2, "generation": prev["generation"]}]),
    "generation_changes_mid": _case("g-y", _spec(generations=["g1", "g2"])),
    "generation_changes_mid_then_memory": _case("g-y2", _spec(generations=["g1", "g2", "g2"]),
                                                calls=[{"limit": 2}, {"offset": 2, "limit": 2}]),
    "generation_changes_between_token": _case("g-z", _spec(generations=["g1", "g1", "g2"]),
                                              calls=[{"limit": 2}, _next("impact", limit=2)]),
    "generation_changes_between_memory": _case("g-z2", _spec(generations=["g1", "g1", "g2"]),
                                               calls=[{"limit": 2}, _next_memory("impact", limit=2)]),
    "generation_legacy_and_none": _case("g-z3", _spec(generations=["legacy", "legacy", None, None]),
                                        calls=[{"limit": 2}, _next("impact", limit=2), {"canonical_id": "s2"}]),
    "big_item_sources": _case("g-big1", _big_spec("sources"), calls=[{"canonical_id": "h0", "page_bytes": 1500}]),
    "big_item_route": _case("g-big2", _big_spec("route"), calls=_to_end(_BIG_ROUTE, "impact", **_BIG_ROUTE)),
    "big_item_clipped": _case("g-big3", _big_spec("clipped"), calls=[{"canonical_id": "h0", "page_bytes": 600}]),
    "big_item_sources_offset": _case("g-big4", _big_spec("sources"), calls=[{"canonical_id": "h0", "page_bytes": 3000,
                                                                             "flow_depth": 0}]),
    "big_item_assumptions_light": _case("g-big5", _big_spec("assumption"), calls=[{"canonical_id": "h0", "page_bytes": 3000,
                                                                                  "evidence_limit": 0}]),
    "big_item_assumptions_long": _case("g-big6", _big_spec("assumption_long"), calls=[{"canonical_id": "h0", "page_bytes": 2970,
                                                                                       "evidence_limit": 0}]),
    "page_2605_margin": _case("g-pm1", calls=[{"depth": 8, "page_bytes": 2605}]),
    "page_2385_docs_share": _case("g-pm2", calls=[{"depth": 8, "page_bytes": 2385}]),
    "page_2229_victim_order": _case("g-pm3", calls=[{"depth": 8, "page_bytes": 2229}]),
    "page_3971_spare_margin": _case("g-pm4", calls=[{"depth": 8, "page_bytes": 3971, "limit": 2}]),
    "page_2660_spare_margin": _case("g-pm5", calls=[{"depth": 8, "page_bytes": 2660}]),
    "next_page_1073_budget": _case("g-pm6", calls=[{"depth": 8, "page_bytes": 1073},
                                                    _next("impact", depth=8, page_bytes=1073)]),
    "sensitive_node_mid_route": _case("g-mid", _spec(edges=BASE["edges"] + [_e("m9", "m5", "INVOKES", "sysA/src/via_cred.py", 3)],
                                                     nodes={**BASE["nodes"], "m9": _n("via_cred", "Module", "sysA/src/via_cred.py")})),
    "docs_same_path_and_target": _case("g-dt", _spec(docs=[
        {"cid": "docz", "name": "shared", "path": "sysA/docs/shared.md", "tcid": "s1", "tname": "t", "tpath": "p", "via": "mention", "line": 9},
        {"cid": "doca", "name": "shared", "path": "sysA/docs/shared.md", "tcid": "s1", "tname": "t", "tpath": "p", "via": "mention", "line": 2},
        {"cid": "doca", "name": "shared", "path": "sysA/docs/shared.md", "tcid": "s1", "tname": "t", "tpath": "p", "via": "link", "line": 5}])),
    "file_limit_equals_total": _case("g-f7", calls=[{"limit": 7, "flow_depth": 0}]),
    "file_impact_only": _case("g-f1", calls=[{"limit": 2, "flow_depth": 0}]),
    "file_flow_only": _case("g-f2", calls=[{"canonical_id": "r1", "limit": 2}]),
    "file_both": _case("g-f3", calls=[{"limit": 2}]),
    "file_symlink_dir": _case("g-f4", calls=[{"limit": 2}], symlink=True),
    "file_no_out_dir": _case("g-f5", calls=[{"limit": 2}], out=None),
    "file_not_first_page": _case("g-f6", calls=[{"limit": 2, "part": "flow"}, _next("impact", limit=2)]),
    "start_sensitive_name": _case("g-s1", calls=[{"canonical_id": "m5"}]),
    "start_excluded": _case("g-s2", rules=[{"path": "sysA/src/billing_core.py", "kind": "exclude", "target_type": "file"}]),
    "start_document_code_layer": _case("g-s3", calls=[{"canonical_id": "k1"}], code_only=True, with_documents=False),
    "start_document_both_layers": _case("g-s4", calls=[{"canonical_id": "k1"}]),
    "start_unknown": _case("g-s5", calls=[{"canonical_id": "nope"}]),
    "overload_entities": _case("g-o1", _spec(faults=_fault("entities", "timeout"))),
    "overload_generation_first": _case("g-o2", _spec(faults=_fault("generation", "rows"))),
    "overload_start_nodes": _case("g-o3", _spec(faults=_fault("start", "timeout"))),
    "overload_expand": _case("g-o4", _spec(faults=_fault("expand_struct", "timeout", 2))),
    "overload_probe": _case("g-o5", _spec(faults=_fault("probe_struct", "rows")), calls=[{"depth": 1}]),
    "overload_flow": _case("g-o6", _spec(faults=_fault("expand_flow", "timeout", 2))),
    "overload_docs": _case("g-o7", _spec(faults=_fault("docs", "timeout"))),
    "overload_unresolved": _case("g-o8", _spec(faults=_fault("unresolved", "rows"))),
    "overload_plugin_failures": _case("g-o9", _spec(faults=_fault("plugin_failures", "timeout"))),
    "overload_unparsed": _case("g-o10", _spec(faults=_fault("unparsed", "timeout"))),
    "overload_generation_second": _case("g-o11", _spec(faults=_fault("generation", "timeout", 2))),
    "overload_docs_and_unresolved": _case("g-o12", _spec(faults=_fault("docs", "rows") + _fault("unresolved", "timeout"))),
    "overload_docs_part": _case("g-o13", _spec(faults=_fault("docs", "timeout")), calls=[{"part": "related_documents"}]),
    "era_old": _case("g-e1", _spec(era="old")),
    "depth_truncated": _case("g-d1", calls=[{"depth": 1, "flow_depth": 1}]),
    "no_unresolved_stored": _case("g-d2", _spec(unresolved=None, plugin_failures=None, unparsed=None)),
    "period_latest_view_inherited": _case("g-pv1", copy.deepcopy(PERIOD), calls=[{"canonical_id": "pa26"}]),
    "period_latest_view_light": _case("g-pv2", copy.deepcopy(PERIOD), calls=[{"canonical_id": "pa26", "evidence_limit": 0}]),
    "period_superseded_start": _case("g-pv3", copy.deepcopy(PERIOD), calls=[{"canonical_id": "pa24"}]),
    "period_unmarked_start_latest_view": _case("g-pv4", {**copy.deepcopy(PERIOD), "generation_of_marks": "g-pv4"},
                                               calls=[{"canonical_id": "pz"}]),
    "period_marks_check_cut_view_note": _case("g-pv5", {**copy.deepcopy(PERIOD), "generation_of_marks": "g-pv5",
                                                        "faults": _fault("marks", "timeout")}, calls=[{"canonical_id": "pz"}]),
}
