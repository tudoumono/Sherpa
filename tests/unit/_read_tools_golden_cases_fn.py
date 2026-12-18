"""読み取りの道具の出力の固定のケース（グラフの道具）。

Neo4j の偽物（`neo`）は `[問い合わせの部分文字列（&& で複数）, 行の列]` の先頭一致で答える。名前・本文はすべて架空のもの。
"""
from __future__ import annotations

import json

from _read_tools_golden_cases import BASE

_ANCHOR = "RETURN DISTINCT n.canonical_id AS cid&&n.name = $term"
_ANCHOR_TEXT = "RETURN DISTINCT n.canonical_id AS cid"
_NB = "head(collect(p)) AS path"
_ERA = "m.schema_era AS era"
_UNRES = "m.unresolved_stored AS stored"
_CAND = "n.qualified_name AS qname"
FILES = {**BASE, "sysA/src/sub.cbl": "       PROGRAM-ID. SUBPGM.\n", "sysA/docs/呼び出し.md": "# 呼び出し\nCALCFEE を呼ぶ\n"}


def _edge(frm: str, to: str, doc=None, line=None, sources=None, typ="INVOKES", **kw) -> dict:
    return {"type": typ, "from": frm, "to": to, "doc": doc, "line": line, "via": kw.get("via"),
            "sources": json.dumps(sources, ensure_ascii=False) if sources is not None else None,
            "sources_overflow": kw.get("overflow"), "confirm": None, "assumption": None}


def _nb(name: str, label: str, dist: int, edges: list, cid: str | None = None) -> dict:
    return {"cid": cid or f"{label}:{name}", "name": name, "label": label, "status": "active",
            "path_names": ["CALCFEE", name], "edges": edges, "dist": dist}


_SRC_OK = {"doc_id": "sysA/src/calc.cbl", "line": 3, "evidence_text": "CALL 'SUBPGM'"}
_CARDS = [
    _nb("SUBPGM", "Module", 1, [_edge("CALCFEE", "SUBPGM", "sysA/src/calc.cbl", 3,
                                      [_SRC_OK, {"doc_id": "消えた/旧.cbl", "line": 1},
                                       {"file": "sysA/docs/secret.env"}, _SRC_OK, _SRC_OK, _SRC_OK], via="call", overflow=2)]),
    _nb("旧資料", "Document", 1, [_edge("旧資料", "CALCFEE", "消えた/旧.md", 1, typ="DOCUMENTS")]),
    _nb("FEEREC", "Copybook", 2, [_edge("CALCFEE", "FEEREC", typ="COPIES"),
                                  _edge("FEEREC", "SUBPGM", "消えた/旧.cpy", 2, typ="COPIES"),
                                  _edge("SUBPGM", "x", "sysA/src/sub.cbl", 1)]),
    _nb("FEE-AMT", "DataItem", 2, [_edge("CALCFEE", "FEE-AMT", typ="CONTAINS")]),
    _nb("TBL_FEE", "Table", 2, [_edge("CALCFEE", "TBL_FEE", typ="ACCESSES", via="sql")]),
]
_UNRES_ROW = [{"stored": True, "node_total": 1, "ov_total": 0,
               "head": [{"path": "sysA/src/calc.cbl",
                         "u": json.dumps([{"name": "CALCFEE", "reason": "unresolved", "line": 3, "kind": "CALL"}])}]}]
_GRAPH = [[_ANCHOR, [{"cid": "Module:CALCFEE", "name": "CALCFEE"}]], [_NB, _CARDS], [_ERA, "ERA_OK"], [_UNRES, _UNRES_ROW]]


def _gn(name="CALCFEE", **kw) -> dict:
    args = {"name": name, **kw.pop("args", {})}
    return {"tool": "graph_neighbors", "args": args, "kw": {"graph_only": True, **kw.pop("kw", {})}, **kw}


_CAND_ROWS = [{"cid": f"Module:P{i}", "label": "Module", "name": f"P{i}", "path": f"sysA/src/p{i}.cbl", "qname": None,
               "status": "active", "period": None, "period_place": None} for i in range(8)]

CASES: dict[str, dict] = {
    "gn_args_and_layers": {"files": FILES, "neo": _GRAPH, "calls": [
        _gn(kw={"layer": "docs"}), _gn(kw={"layer": "code"}), _gn(args={"kind": "Bogus"}),
        _gn(args={"path_prefix": "../x"}), _gn(args={"path_prefix": "sysB"}, scope=["sysA"]), _gn(""),
        _gn(args={"kind": " Module "}, kw={"layer": "both"})]},
    "gn_cards": {"files": FILES, "neo": _GRAPH, "calls": [
        _gn(), _gn(args={"offset": 2}), _gn(args={"offset": "x"}), _gn(args={"offset": -3}), _gn(args={"offset": 50}),
        _gn(args={"path_prefix": "sysA"}), _gn(scope=["sysA/src"])]},
    "gn_cards_clipped": {"files": FILES, "neo": _GRAPH, "calls": [
        _gn(kw={"tool_result_max_bytes": 400}), _gn(args={"offset": 1}, kw={"tool_result_max_bytes": 400}),
        _gn(kw={"tool_result_max_bytes": 1})]},
    "gn_many_cards": {"files": FILES, "neo": [
        [_ANCHOR, [{"cid": "Module:CALCFEE", "name": "CALCFEE"}]],
        [_NB, [_nb(f"M{i:02d}", "Module", 1, [_edge("CALCFEE", f"M{i:02d}")]) for i in range(35)]],
        [_ERA, "ERA_OK"]], "calls": [_gn(), _gn(args={"offset": 30})]},
    "gn_timeout": {"files": FILES, "neo": [[_ANCHOR, [{"cid": "Module:CALCFEE", "name": "CALCFEE"}]],
                                           [_NB, {"raise": "timeout"}], [_ERA, "ERA_OK"]],
                   "calls": [_gn(), _gn(args={"offset": 1})]},
    "gn_timeout_clipped": {"files": FILES, "neo": [[_ANCHOR + "&&$lim", {"raise": "timeout"}],
                                                   [_ANCHOR, [{"cid": "Module:CALCFEE", "name": "CALCFEE"}]],
                                                   [_NB, _CARDS], [_ERA, "ERA_OK"]],
                           "calls": [_gn(kw={"tool_result_max_bytes": 400})]},
    "gn_too_broad": {"files": FILES, "neo": [[_ANCHOR, [{"cid": f"Module:X{i}", "name": "CALCFEE"} for i in range(51)]],
                                             [_ERA, "ERA_OK"]], "calls": [_gn()]},
    "gn_era_old": {"files": FILES, "neo": [[_ERA, "ERA_OLD"]], "calls": [
        _gn(), _gn(kw={"graph_only": False}), {"tool": "graph_resolve", "args": {"name": "CALC"}}]},
    "gn_failures": {"files": FILES, "neo": [[_ANCHOR_TEXT, {"raise": "internal"}]], "calls": [
        _gn(), _gn(kw={"graph_only": False})]},
    "gn_unavailable": {"files": FILES, "neo_open": "unavailable", "calls": [
        _gn(), _gn(kw={"graph_only": False}), {"tool": "graph_resolve", "args": {"name": "CALC"}}]},
    "gn_grep_path": {"files": FILES, "neo": [[_ANCHOR_TEXT, [{"cid": "Module:CALCFEE", "name": "CALCFEE"}]],
                                             [_NB, _CARDS], [_ERA, "ERA_OK"], [_UNRES, _UNRES_ROW]],
                     "calls": [_gn(kw={"graph_only": False}), _gn(args={"kind": "Module"}, kw={"graph_only": False})]},
    "gn_grep_deadline": {"files": FILES, "clock": {"jump_after": 3},
                         "neo": [[_ANCHOR_TEXT, [{"cid": "Module:CALCFEE", "name": "CALCFEE"}]], [_NB, _CARDS],
                                 [_ERA, "ERA_OK"]],
                         "calls": [_gn(kw={"graph_only": False, "partial_on_deadline": True, "deadline": 2000.0})]},
    # ---- graph_resolve・graph_impact ----
    "graph_resolve_impact": {"files": FILES, "neo": [[_CAND, _CAND_ROWS], [_ERA, "ERA_OK"]], "calls": [
        {"tool": "graph_resolve", "args": {"name": "P"}},
        {"tool": "graph_resolve", "args": {"name": "P"}, "kw": {"layer": "docs"}},
        {"tool": "graph_resolve", "args": {"name": "P"}, "kw": {"layer": "code"}},
        {"tool": "graph_resolve", "args": {"name": "P", "path_prefix": "../x"}},
        {"tool": "graph_resolve", "args": {"name": "P", "path_prefix": "sysA"}, "scope": ["sysA/src"]},
        {"tool": "graph_resolve", "args": {"name": "P"}, "kw": {"tool_result_max_bytes": 400}},
        {"tool": "graph_resolve", "args": {"name": "P"}, "kw": {"tool_result_max_bytes": 1}},
        {"tool": "graph_resolve", "args": {}},
        {"tool": "graph_impact", "args": {"canonical_id": "Module:P1"}},
        {"tool": "graph_impact", "args": {"canonical_id": "Module:P1"}, "kw": {"tool_result_max_bytes": 1}},
        {"tool": "graph_impact", "args": {}}]},
}
