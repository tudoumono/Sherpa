"""影響たどりの出力の固定が共用する偽の Neo4j のセッション（小さなグラフの指定に、問い合わせの引数で答える）。

`world_impact`・`graph_tools._impact` のケース（`_function_golden_cases_world_impact.py`・`_function_golden_cases_graph_impact.py`）が使う。
- グラフの指定: `nodes`（cid → name・label・path・top・status・analyzer・period・qname・latest・latest_basis）・
  `edges`（src -[type]-> dst と doc・line・via・sources・views など。`$view` があれば `views` に含む辺だけ答える）・
  `era`（ok・old・empty）・`generations`（世代を読む n 回目の値）・`docs`・`unresolved`・`plugin_failures`・`unparsed`。
- 過負荷の指定 `faults`: `{"kind": 種類, "nth": n, "error": "timeout"|"rows"|"internal"}`（その種類の n 本目）か、
  `{"kind": 種類, "min_frontier": k, "error": "rows"}`（`$frontier` が k 件以上のときは毎回）・
  `{"kind": 種類, "frontier_has": cid, "error": "rows"}`（`$frontier` にその cid があるときは毎回）。
- 送った問い合わせは、種類・文字列のハッシュ・引数を送った順に `log` へ溜める。
"""
from __future__ import annotations

import hashlib
import json
import re

_SENSITIVE_KEYS = ("s_exact", "s_pre", "s_ext")
_ROWS_OVER = 10001


def neo_error(kind: str) -> BaseException:
    from neo4j.exceptions import ClientError
    if kind == "timeout":
        class _Timeout(ClientError):
            code = "Neo.ClientError.Transaction.TransactionTimedOut"
        return _Timeout("fake timeout")
    return ClientError("fake internal error")


class _Record:
    def __init__(self, row):
        self._row = row

    def data(self):
        return dict(self._row)


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def __iter__(self):
        return iter(_Record(r) for r in self._rows)

    def consume(self):
        return None

    def data(self):
        return [dict(r) for r in self._rows]


def _kind(text: str) -> str:
    if "n.latest IS NOT NULL" in text:
        return "marks"
    if "s.canonical_id IN $starts" in text:
        return "start"
    if "n.canonical_id IN $frontier" in text:
        flow = "[e:FLOWS_TO]" in text
        probe = "RETURN 1 AS x LIMIT 1" in text
        return ("probe_" if probe else "expand_") + ("flow" if flow else "struct")
    if "count(n) AS c, m.schema_era AS era" in text:
        return "era"
    if "AS g," in text:
        return "generation"
    if "[r:DOCUMENTS]" in text:
        return "docs"
    if "n.unresolved_names" in text:
        return "unresolved"
    if "m.plugin_failures AS pf" in text:
        return "plugin_failures"
    if "m.unparsed_sources AS us" in text:
        return "unparsed"
    if "n.canonical_id IN $cids" in text:
        return "entities"
    return "other"


def _param_view(k, v):
    if k in _SENSITIVE_KEYS:
        return "sha:" + hashlib.sha1(json.dumps(v, ensure_ascii=False).encode()).hexdigest()[:8]
    if k == "seen":
        return ["<seen>"] + sorted(v)
    return v


def _in_scope(path, prefixes) -> bool:
    if not prefixes:
        return True
    return path is not None and any(path == p or path.startswith(p + "/") for p in prefixes)


def _excluded(path, p) -> bool:
    if path is None:
        return False
    return path in (p.get("x_exact") or []) or any(path.startswith(x) for x in (p.get("x_pre") or []))


def _sensitive(path, p) -> bool:
    if "s_exact" not in p:
        return False
    name = (path or "").rsplit("/", 1)[-1].lower()
    return name in p["s_exact"] or any(name.startswith(x) for x in p["s_pre"]) or any(name.endswith(x) for x in p["s_ext"])


class GraphSession:
    """グラフの指定 `spec` に答える `session.run` だけを持つ偽物。"""

    def __init__(self, spec: dict):
        self.spec = spec
        self.nodes = spec.get("nodes") or {}
        self.edges = spec.get("edges") or []
        self.log: list = []
        self._count: dict = {}

    # ---- 記録と過負荷 ----
    def run(self, query, parameters=None, **kw):
        text = " ".join(str(getattr(query, "text", query)).split())
        params = {**(parameters or {}), **kw}
        kind = _kind(text)
        n = self._count[kind] = self._count.get(kind, 0) + 1
        entry = {"kind": kind, "n": n, "sha": hashlib.sha1(text.encode()).hexdigest()[:10]}
        if hasattr(query, "timeout"):
            entry["timeout"] = query.timeout
        entry["params"] = {k: _param_view(k, v) for k, v in params.items()}
        self.log.append(entry)
        for f in self.spec.get("faults") or []:
            if f["kind"] != kind:
                continue
            if "nth" in f:
                hit = f["nth"] == n
            elif "frontier_has" in f:
                hit = f["frontier_has"] in (params.get("frontier") or [])
            else:
                hit = len(params.get("frontier") or []) >= f.get("min_frontier", 1)
            if not hit:
                continue
            entry["fault"] = f["error"]
            if f["error"] == "rows":
                return _Result([{"x": i} for i in range(_ROWS_OVER)])
            raise neo_error(f["error"])
        m = re.search(r"\[e:([A-Z_|]+)\]", text)
        params["_rel"] = set(m.group(1).split("|")) if m else set()
        return _Result(getattr(self, "_" + kind)(params))

    # ---- 種類ごとの答え ----
    def _visible(self, cid, p, *, scope=True) -> bool:
        node = self.nodes.get(cid)
        if node is None:
            return False
        if scope and not _in_scope(node["path"], p.get("prefixes")):
            return False
        if _excluded(node["path"], p):
            return False
        return bool(p.get("incl")) or node.get("status", "active") == "active"

    def _start(self, p):
        gen = self.spec.get("generation_of_marks")   # 期の印の有無の覚えはプロセスの中で世代ごと＝ケースごとに別の値にする
        return [{"cid": c, "name": self.nodes[c]["name"], "path": self.nodes[c]["path"], "latest": self.nodes[c].get("latest"),
                 "gen": gen} for c in p["starts"] if self._visible(c, p)]

    def _entities(self, p):
        out = []
        for c in p["cids"]:
            if not self._visible(c, p):
                continue
            nd = self.nodes[c]
            out.append({"cid": c, "label": nd["label"], "name": nd["name"], "path": nd["path"], "qname": nd.get("qname"),
                        "period": nd.get("period"), "period_place": nd.get("period_place")})
        return out

    def _flow_ok(self, path, p) -> bool:
        return path is not None and _in_scope(path, p.get("prefixes")) and not _sensitive(path, p) and not _excluded(path, p)

    def _edge_rows(self, p, *, flow: bool):
        rows = []
        for e in self.edges:
            if e["type"] not in p["_rel"]:
                continue
            near, far = (e["src"], e["dst"]) if flow else (e["dst"], e["src"])
            if near not in p["frontier"] or far not in self.nodes:
                continue
            if not p.get("incl") and e.get("status", "active") != "active":
                continue
            if p.get("view") and e.get("views") and p["view"] not in e["views"]:
                continue
            m = self.nodes[far]
            if flow:
                if not (self._flow_ok(m["path"], p) and self._flow_ok(self.nodes[near]["path"], p)) \
                        or _excluded(m["path"], p) or (not p.get("incl") and m.get("status", "active") != "active"):
                    continue
                if e.get("via") in ("read_file", "write_file") and not any(self._flow_ok(b, p) for b in e.get("binding_paths") or []):
                    continue
            elif not self._visible(far, p):
                continue
            rows.append({"cid": far, "name": m["name"], "label": m["label"], "status": m.get("status", "active"),
                         "dpath": m["path"], "top": m.get("top"), "analyzer": m.get("analyzer"), "period": m.get("period"),
                         "period_place": m.get("period_place"), "latest_basis": m.get("latest_basis"), "to_cid": near,
                         "edge": {"type": e["type"], "doc": e.get("doc"), "line": e.get("line"), "via": e.get("via"),
                                  "sources": json.dumps(e["sources"], ensure_ascii=False) if e.get("sources") else None,
                                  "sources_overflow": e.get("sources_overflow"), "confirm": e.get("confirm"),
                                  "assumption": e.get("assumption")}})
        return rows

    def _expand_struct(self, p):
        return self._edge_rows(p, flow=False)

    def _expand_flow(self, p):
        return self._edge_rows(p, flow=True)

    def _probe(self, p, flow):
        return [{"x": 1}] if any(r["cid"] not in p["seen"] for r in self._edge_rows(p, flow=flow)) else []

    def _probe_struct(self, p):
        return self._probe(p, False)

    def _probe_flow(self, p):
        return self._probe(p, True)

    def _era(self, p):
        from sherpa.ingest import world_neo4j
        era = self.spec.get("era", "ok")
        if era == "empty":
            return [{"c": 0, "era": None}]
        return [{"c": 1, "era": world_neo4j.GRAPH_SCHEMA_ERA if era == "ok" else "old-era"}]

    def _generation(self, p):
        gens = self.spec.get("generations", ["g1"])
        g = gens[min(self._count["generation"], len(gens)) - 1]
        if g is None:
            return []
        if g == "legacy":
            return [{"g": None, "nc": 7, "ec": 9, "era": "e0"}]
        return [{"g": g, "nc": 1, "ec": 1, "era": "e0"}]

    def _docs(self, p):
        return [dict(d) for d in self.spec.get("docs") or [] if d["tcid"] in p["cids"]]

    def _unresolved(self, p):
        u = self.spec.get("unresolved")
        return [dict(u)] if u else []

    def _plugin_failures(self, p):
        pf = self.spec.get("plugin_failures")
        return [{"pf": json.dumps(pf, ensure_ascii=False)}] if pf is not None else []

    def _unparsed(self, p):
        us = self.spec.get("unparsed")
        return [{"us": json.dumps(us, ensure_ascii=False)}] if us is not None else []

    def _marks(self, p):
        return [{"x": 1}] if any(n.get("latest") is not None for n in self.nodes.values()) else []

    def _other(self, p):
        return []


def overload_view(e) -> dict | None:
    """`GraphQueryOverloadError` を比べられる形へ。"""
    if e is None:
        return None
    return {"type": type(e).__name__, "reason": e.reason, "world": e.world, "rows": e.rows, "message": str(e)}


def path_rules_env(world: str, rules: list):
    """管理者の優先・除外の設定を環境変数の写しで渡す `with` の中身（DB を読ませない）。"""
    import contextlib
    import os

    @contextlib.contextmanager
    def _ctx():
        saved = os.environ.get("SHERPA_MCP_PATH_RULES")
        os.environ["SHERPA_MCP_PATH_RULES"] = json.dumps({world: rules}, ensure_ascii=False)
        try:
            yield
        finally:
            if saved is None:
                os.environ.pop("SHERPA_MCP_PATH_RULES", None)
            else:
                os.environ["SHERPA_MCP_PATH_RULES"] = saved
    return _ctx()
