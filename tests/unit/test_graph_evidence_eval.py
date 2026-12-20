"""架空の graph_resolve と graph_impact の戻りを再生する。"""
from __future__ import annotations

from copy import deepcopy
import json

import pytest

from scripts.bench.graph_evidence_eval import evaluate, main

_START = {"canonical_id": "s", "kind": "Module", "name": "RATE", "path": "north/rate.cbl"}
_OTHER = {**_START, "canonical_id": "old", "path": "south/rate.cbl"}
_BASE = {"from": "b", "to": "s", "type": "INVOKES", "doc": "north/b.cbl", "line": 15, "confirm": "confirmed"}
_DIRECT = {"from": "j", "to": "s", "type": "INVOKES", "doc": "north/j.jcl", "line": 5, "confirm": "confirmed"}
_VIA = {"from": "j", "to": "b", "type": "INVOKES", "doc": "north/j.jcl", "line": 11,
        "confirm": "conditional", "assumption": ["parent_by_order"]}


@pytest.fixture
def case():
    page = {
        "start": _START, "count": 2, "generation": "1.a",
        "coverage": {"complete": True, "limits": [], "omitted": 0, "depth": {"requested": 5, "truncated": False}},
        "exploration": {"complete": True, "limits": [], "depth_truncated": False},
        "transfer": {"part": "impact", "total": 2, "offset": 0, "returned": 2,
                     "next_offset": None, "has_more": False, "complete": True},
        "impact": [
            {"canonical_id": "b", "name": "B", "kind": "Module", "path": "north/b.cbl", "distance": 1,
             "trace": ["B", "RATE"], "route": [0], "confirm": "confirmed"},
            {"canonical_id": "j", "name": "J", "kind": "Batch", "path": "north/j.jcl", "distance": 1,
             "trace": ["J", "RATE"], "route": [1], "confirm": "confirmed"},
        ],
        "edges": [_BASE, _DIRECT, _VIA],
        "unresolved": {"available": True, "items": [{"path": "north/u.cbl", "reason": "ambiguous_reference"}], "omitted": 1},
    }
    return {"start": "s", "routes": [[_DIRECT], [_VIA, _BASE]],
            "graph_resolve": {"candidates": [_START], "count": 1, "coverage": {"complete": True}},
            "graph_impact": [deepcopy(page)]}


@pytest.mark.parametrize("result,expected", [
    (None, "missing"),
    ({"candidates": [], "coverage": {"complete": True}}, "empty"),
    ({"candidates": [], "coverage": {"complete": False}}, "incomplete"),
    ({"candidates": [], "error_code": "graph_unavailable"}, "error"),
    ({"candidates": [_OTHER], "coverage": {"complete": True}}, "miss"),
    ({"candidates": [_START, _OTHER], "coverage": {"complete": True}}, "ambiguous"),
])
def test_resolve_distinguishes_missing_incomplete_and_same_name(case, result, expected):
    out = evaluate({**case, "graph_resolve": result, "graph_impact": []})
    assert out["resolve"] == expected and out["start"] == "missing"
    assert out["impact_transfer_complete"] is None and out["exploration_complete"] is None


def test_wrong_start_or_failed_impact_does_not_credit_the_expected_routes(case):
    page = case["graph_impact"][0]
    for wrong, expected in (({**page, "start": _OTHER}, "mismatch"), ({"error": "graph_start_not_found"}, "error")):
        out = evaluate({**case, "graph_impact": [wrong]})
        assert out["resolve"] == "match" and out["start"] == expected
        assert all(row["status"] == "unobserved" for row in out["routes"])


def test_saved_result_distinguishes_conditional_alternative_from_representative(case, tmp_path, capsys):
    saved = tmp_path / "example.json"
    saved.write_text(json.dumps(case), encoding="utf-8")
    main([str(saved)])
    out = json.loads(capsys.readouterr().out)
    direct, other = out["routes"]
    assert direct["status"] == "representative" and direct["confirm"] == "confirmed"
    assert other["status"] == "alternative" and other["confirm"] == "conditional"
    assert other["assumption"] == ["parent_by_order"] and other["conditions_match"] is True
    assert out["unresolved_min"] == 2


@pytest.mark.parametrize("changes", [{"assumption": ["variance"]}, {"confirm": "confirmed", "assumption": []}])
def test_changed_condition_is_detected_even_if_the_edge_location_matches(case, changes):
    case["graph_impact"][0]["edges"][2].update(changes)
    assert evaluate(case)["routes"][1]["conditions_match"] is False


@pytest.mark.parametrize("limited", ["other_line", "omitted", "light"])
def test_unseen_route_is_not_disproved_by_complete_node_transfer(case, limited):
    page = case["graph_impact"][0]
    if limited == "other_line":
        page["edges"][2]["line"] += 1
    elif limited == "omitted":
        page["edges"].pop()
        page["edges_omitted"] = 1
    else:
        del page["edges"]
        page["list_form"] = "light"
        for item in page["impact"]:
            del item["route"], item["trace"]
            item["via"] = ["INVOKES"]
    out = evaluate(case)
    assert out["exploration_complete"] and out["impact_transfer_complete"]
    assert out["routes"][1]["status"] == "unobserved" and out["routes"][1]["conditions_match"] is None
    assert out["routes"][1]["target_received"] is True
    assert out["edges_omitted"] == [page.get("edges_omitted", 0)]


def test_flow_and_unresolved_are_separate_from_structural_dependencies(case):
    page = case["graph_impact"][0]
    page["flow_candidates"] = [{"canonical_id": "f", "name": "F", "path": "north/f.cbl", "route": [3], "flow_edges": 1}]
    page["edges"].append({"from": "f", "to": "s", "type": "FLOWS_TO", "doc": "north/f.cbl", "line": 9})
    page["unresolved"] = {"available": False, "items": [], "omitted": 0}
    case["routes"].append([{**page["edges"][3], "type": "INVOKES"}])
    out = evaluate(case)
    assert out["flow_received"] == 1 and out["unresolved_min"] is None
    assert out["routes"][2]["target_received"] is False and out["routes"][2]["status"] == "unobserved"


def test_edge_numbers_are_local_and_the_last_page_does_not_prove_receipt_of_the_first(case):
    first = case["graph_impact"][0]
    last = deepcopy(first)
    first["impact"] = first["impact"][:1]
    first["edges"] = [_BASE]
    first["transfer"].update(returned=1, next_offset=1, has_more=True, complete=False)
    first["coverage"].update(complete=False, limits=[{"kind": "result_cap", "stage": "impact"}])
    last["impact"] = [{**last["impact"][1], "route": [0]}]
    last["edges"] = [_DIRECT]
    last["transfer"].update(offset=1, returned=1)
    partial = evaluate({**case, "graph_impact": [last]})
    assert partial["impact_transfer_complete"] is False and partial["exploration_complete"] is True
    first["exploration"].update(complete=False, depth_truncated=True, limits=[{"kind": "depth", "stage": "impact"}])
    out = evaluate({**case, "graph_impact": [first, last]})
    assert out["impact_transfer_complete"] is True and out["exploration_complete"] is False
    assert out["routes"][0]["status"] == "representative"


def test_evidence_cannot_be_joined_across_generations(case):
    first = case["graph_impact"][0]
    second = {**first, "generation": "2.a", "edges": first["edges"][:2]}
    with pytest.raises(ValueError, match="generation"):
        evaluate({**case, "graph_impact": [first, second]})


@pytest.mark.parametrize("route", [[-1], [99], [False], [1]])
def test_wrong_edge_reference_or_direction_is_rejected(case, route):
    case["graph_impact"][0]["impact"][0]["route"] = route
    with pytest.raises(ValueError, match="route"):
        evaluate(case)


def test_representative_route_must_keep_the_assumptions_of_its_edges(case):
    page = case["graph_impact"][0]
    page["edges"] = [_BASE, _VIA]
    job = page["impact"][1]
    job.update(distance=2, trace=["J", "B", "RATE"], route=[1, 0], confirm="conditional", assumption=["parent_by_order"])
    route = evaluate(case)["routes"][1]
    assert route["status"] == "representative" and route["conditions_match"] is True
    job["assumption"] = []
    assert evaluate(case)["routes"][1]["conditions_match"] is False


def test_saved_rows_must_agree_with_the_transfer_record(case):
    case["graph_impact"][0]["impact"].pop()
    with pytest.raises(ValueError, match="returned"):
        evaluate(case)


def test_anchor_timeout_is_unfinished_exploration_without_an_impact_list(case):
    timeout = {"impact": [], "count": None, "exploration": {"complete": False, "limits": [{"kind": "timeout", "stage": "anchor"}]}}
    out = evaluate({**case, "graph_impact": [timeout]})
    assert out["start"] == "incomplete" and out["exploration_complete"] is False
    assert out["impact_transfer_complete"] is None and out["routes"][0]["target_received"] is None


@pytest.mark.parametrize("reverse", [False, True])
def test_two_conditions_at_same_line_keep_their_own_route(case, reverse):
    page = case["graph_impact"][0]
    extra = dict(_DIRECT, confirm="conditional", assumption=["separate_branch"], via="call")
    page["edges"].append(extra)
    if reverse:
        page["edges"][1], page["edges"][3] = page["edges"][3], page["edges"][1]
        page["impact"][1]["route"] = [3]
    case["routes"].append([{k: v for k, v in extra.items() if k != "via"}])
    direct, _, alternate = evaluate(case)["routes"]
    assert direct["conditions_match"] is True and direct["status"] == "representative"
    assert alternate["conditions_match"] is True and alternate["status"] == "alternative"
