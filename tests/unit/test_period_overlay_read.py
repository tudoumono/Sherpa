"""期の重ね合わせの読む側: 影響たどりの見え方の決め方と、起点の候補の並び・置き換わった版の印。"""
from __future__ import annotations

from _function_golden_neo4j import _Result

from sherpa import graph_tools, scope_sel
from sherpa.ingest import world_neo4j as wn
from sherpa.ingest import world_neo4j_view as wv


def test_view_is_decided_by_start_marks():
    assert wn.impact_view([]) is None
    assert wn.impact_view([None, None]) is None
    assert wn.impact_view([False]) == "period"
    assert wn.impact_view([False, False]) == "period"
    assert wn.impact_view([True]) == "latest"
    assert wn.impact_view([True, False]) == "latest"
    assert wn.impact_view([None, False]) == "latest"
    assert wn.impact_view([None], lambda: True) == "latest"   # 期を見分けた資料フォルダの期の外の起点
    assert wn.impact_view([None], lambda: False) is None
    assert wn.impact_view([], lambda: True) is None


class _MarksSession:
    """期の印を持つノードの有無だけに答える。問い合わせの回数を数える。"""

    def __init__(self, marked):
        self.marked, self.queries = marked, []

    def run(self, query, **_p):
        self.queries.append(getattr(query, "text", query))
        return _Result([{"x": 1}] if self.marked else [])


def test_world_marks_are_asked_once_per_world_and_generation(monkeypatch):
    monkeypatch.setattr(wv, "_MARKED", {})
    s = _MarksSession(True)
    assert wv.world_marked(s, "w", "g1") and wv.world_marked(s, "w", "g1")
    assert len(s.queries) == 1                       # 印の有無は 1 回だけ問う
    s.marked = False
    assert not wv.world_marked(s, "w", "g2")         # 作り直した後は問い直す
    assert wv.world_marked(s, "w2", "g1") is False   # 資料フォルダごとに問う
    assert len(s.queries) == 3
    assert not wv.world_marked(s, "w", None)         # 世代が分からない


def test_world_marks_are_unknown_when_the_check_is_cut(monkeypatch):
    monkeypatch.setattr(wv, "_MARKED", {})

    def cut(*_a, **_k):
        raise wn.GraphQueryOverloadError("timeout", world="w")
    monkeypatch.setattr(wn, "_run_read_capped", cut)
    assert wv.world_marked(object(), "w", "g1") is None   # 確かめられなかった
    assert ("w", "g1") not in wv._MARKED              # 打ち切りは覚えない


class _CandidateSession:
    """起点の候補の問い合わせに `rows` を（並べずに）返し、スキーマ世代の確かめには今の世代を返す。"""

    def __init__(self, rows):
        self.rows = rows

    def run(self, query, **_p):
        text = getattr(query, "text", query)
        if "m.schema_era AS era" in text:
            return _Result([{"c": 1, "era": wn.GRAPH_SCHEMA_ERA}])
        return _Result(self.rows)


def _row(cid, path, latest=None, name="PGMA"):
    return {"cid": cid, "label": "Module", "name": name, "path": path, "qname": None, "status": "active",
            "period": None, "period_place": None, "latest": latest}


ROWS = [
    _row("a24", "k/2024/PGMA.cbl", False),
    _row("acct", "acct/PGMA.cbl"),
    _row("a26", "k/2026/PGMA.cbl", True),
    _row("ax", "k/2026/PGMAX.cbl", True, name="PGMAX"),
]


def test_candidates_put_superseded_versions_last_within_exact_matches():
    got = wn.list_world_candidates(_CandidateSession(ROWS), "PGMA", "w", scope_sel.ALL)
    assert [c["canonical_id"] for c in got] == ["acct", "a26", "a24", "ax"]
    assert [c.get("latest") for c in got] == [None, True, False, True]


def test_resolve_marks_only_superseded_versions(monkeypatch):
    rows = wn.list_world_candidates(_CandidateSession(ROWS), "PGMA", "w", scope_sel.ALL)
    monkeypatch.setattr(wn, "list_world_candidates", lambda *a, **k: rows)
    out = graph_tools._resolve(None, "w", scope_sel.ALL, False, name="PGMA", path="", kind="", limit=10)
    flags = {c["canonical_id"]: c.get("superseded") for c in out["candidates"]}
    assert flags == {"acct": None, "a26": None, "a24": True, "ax": None}


class _NeighborSession:
    """起点の印の問い合わせに `anchors`（cid → latest）を返し、近傍の主クエリの引数を覚える。`anchors` が None なら起点の印は読めない（時間切れの縮退）。"""

    def __init__(self, anchors, gen="g1"):
        self.anchors, self.gen, self.params = anchors, gen, None

    def run(self, query, **p):
        text = getattr(query, "text", query)
        if "m.schema_era AS era" in text:
            return _Result([{"c": 1, "era": wn.GRAPH_SCHEMA_ERA}])
        if "a.latest AS latest" in text:
            if self.anchors is None:
                from neo4j.exceptions import Neo4jError
                raise Neo4jError._hydrate_neo4j(
                    code="Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration", message="timed out")
            return _Result([{"cid": c, "latest": v, "gen": self.gen} for c, v in self.anchors.items()])
        if "relationships(p)" in text:
            self.params = p
        return _Result([])


def _related(anchors, marked=True, gen="g1"):
    """近傍をたどり `(主クエリの引数, 注記の並び, 見え方の情報)` を返す。"""
    from sherpa import lens_service
    s, info = _NeighborSession(anchors, gen), {}
    lens_service.neo4j_related(s, list(anchors or {"x": None}), "w", scope_sel.ALL, view_info=info)
    return s.params, [info["view_note"]] if info.get("view_note") else [], info


def test_neighbors_decide_one_view_for_the_whole_anchor_set(monkeypatch):
    monkeypatch.setattr(wv, "world_marked", lambda session, world, gen: True)
    params, notes, _i = _related({"a24": False, "a26": True, "acct": None})     # 名前で取った起点に版が混ざる
    assert (params["view"], params["anchors"], notes) == ("latest", ["a26", "acct"], [])
    params, _n, _i = _related({"a24": False, "b24": False})
    assert (params["view"], params["anchors"]) == ("period", ["a24", "b24"])
    params, _n, _i = _related({"cpyz": None})
    assert (params["view"], params["anchors"]) == ("latest", ["cpyz"])   # 期の外の起点も、期を見分けた資料フォルダなら最新
    monkeypatch.setattr(wv, "world_marked", lambda session, world, gen: False)
    params, _n, _i = _related({"cpyz": None})
    assert params["view"] is None


def test_neighbors_note_when_view_cannot_be_decided(monkeypatch):
    from sherpa import lens_service
    from sherpa.parts.read.kb_tools import graph_run
    monkeypatch.setattr(wv, "world_marked", lambda session, world, gen: None)   # 期の印の有無の確かめが打ち切られた
    params, notes, _i = _related({"cpyz": None})
    assert params["view"] is None and notes == [wv.VIEW_UNKNOWN_NOTE]
    monkeypatch.setattr(wv, "world_marked", lambda session, world, gen: True)
    params, notes, _i = _related(None)                                          # 起点の印と世代を読めなかった
    assert params["view"] is None and notes == [wv.VIEW_UNKNOWN_NOTE]
    params, notes, _i = _related({"cpyz": None})
    assert params["view"] == "latest" and notes == []
    params, notes, _i = _related({})                                            # 起点がグラフに無い（打ち切りではない）
    assert params["view"] is None and notes == []
    for note in (wv.VIEW_UNKNOWN_NOTE, None):
        cards = lens_service._Cards([], lens_service.Coverage())
        cards.view_note = note
        assert graph_run._neighbors_result(cards, [], [], [], 0, 0, None).get("view_note") == note


def test_run_world_impact_carries_the_note_when_marks_are_unknown(monkeypatch):
    import copy

    from _function_golden_cases_world_impact import PERIOD
    from _function_golden_neo4j import GraphSession, path_rules_env
    start = [{"canonical_id": "pz", "label": "Copybook", "name": "CPYZ", "path": "common/copy/CPYZ.cpy"}]
    monkeypatch.setattr(wn, "resolve_world_entity", lambda *a, **k: start)
    spec = {**copy.deepcopy(PERIOD), "generation_of_marks": "g-read-1"}
    with path_rules_env("wr", []):
        monkeypatch.setattr(wn, "world_marked", lambda session, world, gen: None)   # 確かめが安全弁で打ち切られた
        out = wn.run_world_impact(GraphSession(spec), "CPYZ", "wr", scope_sel.ALL)
        assert out["view_note"] == wv.VIEW_UNKNOWN_NOTE and "view" not in out
        assert {i["path"] for i in out["items"]} == {"kikan/2025/src/PGMB.cbl", "kikan/2024/src/PGMB.cbl", "kikan/2024/jcl/JOBA.jcl"}
        monkeypatch.setattr(wn, "world_marked", lambda session, world, gen: True)
        out = wn.run_world_impact(GraphSession(spec), "CPYZ", "wr", scope_sel.ALL)
        assert out["view"] == "latest" and "view_note" not in out



def test_neighbors_result_carries_view_and_superseded_starts(monkeypatch):
    from sherpa import lens_service
    from sherpa.parts.read.kb_tools import graph_run
    monkeypatch.setattr(wv, "world_marked", lambda session, world, gen: True)
    _p, _n, info = _related({"a24": False, "a26": True})
    assert info == {"view": "latest", "superseded_starts": 1}
    cards = lens_service._Cards([], lens_service.Coverage())
    lens_service._carry_view(cards, info)
    res = graph_run._neighbors_result(cards, [], [], [], 0, 0, None)
    assert (res["view"], res["superseded_starts"]) == ("latest", 1) and "view_note" not in res
    plain = graph_run._neighbors_result(lens_service._Cards([], lens_service.Coverage()), [], [], [], 0, 0, None)
    assert not {"view", "superseded_starts", "view_note"} & set(plain)


def _period_impact(starts, **kw):
    import copy

    from _function_golden_cases_world_impact import PERIOD
    from _function_golden_neo4j import GraphSession, path_rules_env
    info: dict = {}
    with path_rules_env("wp", []):
        items = wn.world_impact(GraphSession(copy.deepcopy(PERIOD)), list(starts), "wp", scope_sel.ALL, info=info, **kw)
    return items, info


def test_inherited_is_marked_only_in_the_latest_view():
    items, info = _period_impact(["pa24"])
    assert info["view"] == "period" and not [i for i in items if "inherited" in i]
    items, info = _period_impact(["pa26"])
    assert info["view"] == "latest" and {i["path"] for i in items if i.get("inherited")} == {
        "kikan/2025/src/PGMB.cbl", "kikan/2024/jcl/JOBA.jcl"}


def test_run_world_impact_starts_exclude_superseded_versions(monkeypatch):
    import copy

    from _function_golden_cases_world_impact import PERIOD
    from _function_golden_neo4j import GraphSession, path_rules_env
    starts = [{"canonical_id": c, "label": "Module", "name": "PGMA", "path": PERIOD["nodes"][c]["path"]} for c in ("pa24", "pa26")]
    monkeypatch.setattr(wn, "resolve_world_entity", lambda *a, **k: [dict(x) for x in starts])
    with path_rules_env("wp", []):
        out = wn.run_world_impact(GraphSession(copy.deepcopy(PERIOD)), "PGMA", "wp", scope_sel.ALL)
    assert out["superseded_starts"] == 1
    assert [s["canonical_id"] for s in out["starts"]] == ["pa26"]


LIST = "k/2026/変更一覧.csv"


def _deleted_by(monkeypatch, sources):
    from sherpa import path_rules, period_compare
    monkeypatch.setattr(period_compare, "deletion_sources", lambda world, rel: list(sources) if rel == "k/2025/PGMB.cbl" else [])
    monkeypatch.setattr(path_rules, "rules_for", lambda world: path_rules.EMPTY)


def test_resolve_marks_deleted_versions_apart_from_superseded_ones(monkeypatch):
    _deleted_by(monkeypatch, [LIST])
    rows = [{**_row("b25", "k/2025/PGMB.cbl", False, name="PGMB"), "latest_basis": "deleted"},
            _row("b24", "k/2024/PGMB.cbl", False, name="PGMB")]
    got = wn.list_world_candidates(_CandidateSession(rows), "PGMB", "w", scope_sel.ALL)
    monkeypatch.setattr(wn, "list_world_candidates", lambda *a, **k: got)
    out = graph_tools._resolve(None, "w", scope_sel.ALL, False, name="PGMB", path="", kind="", limit=10)
    flags = {c["canonical_id"]: (c.get("deleted"), c.get("superseded")) for c in out["candidates"]}
    assert flags == {"b25": (True, None), "b24": (None, True)}


def test_a_deleted_start_is_traced_in_its_period_with_a_note():
    info: dict = {}
    starts = {"b25": {"latest": False, "latest_basis": "deleted"}}
    assert wv.pick_view(starts, info) == "period" and info["view_note"] == wv.DELETED_START_NOTE
    plain: dict = {}
    assert wv.pick_view({"b24": {"latest": False}}, plain) == "period" and "view_note" not in plain


def test_mixed_starts_say_only_some_are_deleted():
    info: dict = {}
    starts = {"b25": {"latest": False, "latest_basis": "deleted"}, "b24": {"latest": False}}
    assert wv.pick_view(starts, info) == "period" and info["view_note"] == wv.DELETED_SOME_NOTE


def test_deletion_written_outside_the_reader_scope_is_not_shown_through_the_graph(monkeypatch):
    _deleted_by(monkeypatch, [LIST])
    assert wv.visible_basis("w", "k/2025/PGMB.cbl", "deleted", ["k/2026"]) == "deleted"
    assert wv.visible_basis("w", "k/2025/PGMB.cbl", "deleted", ["k/2025"]) is None
    rows = [{**_row("b25", "k/2025/PGMB.cbl", False, name="PGMB"), "latest_basis": "deleted"}]
    got = wn.list_world_candidates(_CandidateSession(rows), "PGMB", "w", ["k/2025"])
    assert "deleted" not in got[0] and got[0]["latest"] is False and got[0]["not_latest"] is True
    monkeypatch.setattr(wn, "list_world_candidates", lambda *a, **k: got)
    out = graph_tools._resolve(None, "w", ["k/2025"], False, name="PGMB", path="", kind="", limit=10)
    assert {k: v for k, v in out["candidates"][0].items() if k in ("deleted", "superseded", "not_latest")} == {"not_latest": True}
    info: dict = {}
    starts = {"b25": {"latest": False, "latest_basis": wv.visible_basis("w", "k/2025/PGMB.cbl", "deleted", ["k/2025"])}}
    assert wv.pick_view(starts, info) == "period" and "view_note" not in info


def test_deletion_from_an_excluded_list_is_not_shown_through_the_graph(monkeypatch):
    from sherpa import path_rules
    _deleted_by(monkeypatch, [LIST])

    class _Rules:
        def excluded(self, rel):
            return rel == LIST
    monkeypatch.setattr(path_rules, "rules_for", lambda world: _Rules())
    assert wv.visible_basis("w", "k/2025/PGMB.cbl", "deleted", None) is None
