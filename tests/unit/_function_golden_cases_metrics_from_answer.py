"""`sherpa/store/turn_metrics.py::metrics_from_answer` の出力の固定のケース（回答の形ごとに戻り値の全体を記録する）。"""
from __future__ import annotations


def _turn_metrics():
    from sherpa.store import turn_metrics
    return turn_metrics


def targets():
    return [_turn_metrics()]


def _tok(i, c, o, r, cw="absent"):
    t = {"input_tokens": i, "cached_input_tokens": c, "output_tokens": o, "reasoning_output_tokens": r}
    if cw != "absent":
        t["cache_write_tokens"] = cw
    return t


_USAGE = {"provider": "codex", "model": "model-x", "depth_profile": "deep", "reasoning": "high",
          **_tok(100, 40, 30, 10, 7)}
_PARENT = {"role": "parent", "tokens": _tok(60, 20, 20, 5, 3),
           "tools": {"ripgrep_search": {"calls": 3, "bytes": 1200, "max_bytes": 800, "clipped": 1},
                     "read_doc": {"calls": 1}, "": {"calls": 9}, "bad": "x"},
           "rounds": [{}, {}, {}], "compactions": [{}]}
_CHILD_A = {"role": "child", "tokens": _tok(30, 10, 5, 2, 4), "tools": {"es_search": {"calls": 2, "bytes": -5}},
            "rounds": [{}]}
_CHILD_B = {"role": "child", "tokens": _tok(10, 0, 5, True), "tools": [], "rounds": "x", "compactions": [{}, {}]}
_ACTIVITY = {"v": 1, "app_version": "0.0.1", "phases_ms": {"prepare": 12, "agent": -1, "post": True},
             "agents": [_PARENT, _CHILD_A, _CHILD_B, "junk", {"role": None, "tokens": "x"}]}
_FULL_EXTRAS = {
    "stop_kind": "done", "codex_error_code": "", "completion": "partial", "duration_ms": 4321,
    "notices": [{"kind": "no_sources", "text": "a"}, {"kind": "made_up", "text": "b"}, {"kind": "stopped", "text": " "},
                {"kind": 3, "text": "c"}, "x", {"kind": "no_sources", "text": "d"}],
    "limits": {"tool_result_clipped": 2, "search_truncated": "3", "auto_continues": True, "total_budget_hit": True,
               "tool_calls_exhausted": 1, "depth_escalated": False},
    "sources": [{}, {}, {}],
    "call_stats": {"v": 1, "tools": [], "missing": 4, "opened": 5, "opened_unknown": 1},
    "tool_use": {"v": 1, "verdict": "used", "nudged": 1},
    "impact_list": {"v": 1, "traced": 1, "more": 3, "hidden": True,
                    "rows": [{"state": "candidate"}, {"state": "used"}, {"state": "used"}, {"state": "other"}, "x"]},
    "investigation": {"complete": True, "continuations": 2,
                      "counts": {"done": 3, "bad": -1, "flag": True, "x": 1.5, "open": 0}},
    "data": {"claims": [{"status": "confirmed"}, {"status": "unknown", "reason_code": "no_source"},
                        {"status": "unknown"}, {"status": "unknown", "reason_code": 5}, {"status": "inferred"},
                        {"status": "made_up"}, "x", {"status": "unknown", "reason_code": "no_source"}],
             "evidence_gate": {"missing_codes": ["source", "", 3, "source", "design"]}},
}


def _m(answer):
    return lambda tmp: _turn_metrics().metrics_from_answer(answer)


CASES = {
    "not_a_dict": _m(["x"]),
    "none": _m(None),
    "empty": _m({}),
    "usage_only": _m({"usage": dict(_USAGE)}),
    "usage_not_a_dict": _m({"usage": "x", "codex_usage_children": {"found": 1, "missing": 0, **_tok(1, 2, 3, 4)}}),
    "usage_empty_dict": _m({"usage": {}}),
    "usage_bad_values": _m({"usage": {"provider": "", "model": 3, "input_tokens": -1, "cached_input_tokens": True,
                                      "output_tokens": "5", "cache_write_tokens": -2}}),
    "usage_breakdown_parent_and_children": _m({"usage": {**_USAGE, "codex_usage_breakdown": {
        "parent": _tok(70, 30, 20, 8, 5), "children": _tok(30, 10, 10, 2, "x")}}}),
    "usage_breakdown_parent_without_cache_write": _m({"usage": {**_USAGE, "codex_usage_breakdown": {
        "parent": _tok(70, 30, 20, 8), "children": _tok(30, 10, 10, 2)}}}),
    "usage_breakdown_children_and_children_counts": _m({"usage": {**_USAGE, "codex_usage_breakdown": {
        "children": _tok(30, 10, 10, 2, 1)}}, "codex_usage_children": {"found": 2, "missing": 0, **_tok(9, 9, 9, 9, 9)}}),
    "usage_breakdown_children_only": _m({"usage": {**_USAGE, "codex_usage_breakdown": {
        "children": _tok(30, 10, 10, 2, 1)}}}),
    "usage_breakdown_parent_not_a_dict": _m({"usage": {**_USAGE, "codex_usage_breakdown": {"parent": [1], "children": 3}},
                                             "codex_usage_children": {"found": 2, **_tok(5, 6, 7, 8, 9)}}),
    "usage_breakdown_not_a_dict": _m({"usage": {**_USAGE, "codex_usage_breakdown": "x"}}),
    "usage_children_found_and_missing": _m({"usage": dict(_USAGE), "codex_usage_children": {
        "found": 2, "missing": 1, **_tok(20, 5, 5, 1, 3)}}),
    "usage_children_bad_counts": _m({"usage": dict(_USAGE), "codex_usage_children": {"found": -1, "missing": "2"}}),
    "children_without_usage": _m({"codex_usage_children": {"found": 1, "missing": 2, **_tok(1, 1, 1, 1, 1)}}),
    "activity_full": _m({"usage": {**_USAGE, "codex_usage_breakdown": {"parent": _tok(1, 1, 1, 1, 1)}},
                         "activity": _ACTIVITY, **_FULL_EXTRAS}),
    "activity_without_parent": _m({"activity": {"v": 1, "agents": [_CHILD_A, _CHILD_B]}}),
    "activity_empty_agents": _m({"activity": {"v": 1, "agents": [], "phases_ms": "x", "app_version": ""}}),
    "activity_with_children_missing": _m({"activity": _ACTIVITY, "codex_usage_children": {"found": 1, "missing": 1}}),
    "activity_with_children_counts": _m({"activity": {"v": 1, "agents": [_PARENT]},
                                         "codex_usage_children": {"found": 3, "missing": 0}}),
    "activity_wrong_version": _m({"usage": dict(_USAGE), "activity": {"v": 2, "agents": [_PARENT]}}),
    "activity_agents_not_a_list": _m({"usage": dict(_USAGE), "activity": {"v": 1, "agents": {"x": _PARENT}}}),
    "activity_not_a_dict": _m({"activity": [1], "stop_kind": 3, "duration_ms": True}),
    "extras_only": _m(dict(_FULL_EXTRAS)),
    "extras_wrong_shapes": _m({
        "notices": "x", "completion": "made_up", "limits": [1], "sources": "x",
        "call_stats": {"v": 1, "tools": [], "opened": "5"}, "tool_use": {"v": 1, "verdict": "made_up"},
        "impact_list": {"v": 1, "rows": "x", "more": -3}, "investigation": {"counts": [1]},
        "data": {"claims": "x", "evidence_gate": {"missing_codes": "x"}}}),
    "extras_invalid_versions": _m({"call_stats": {"v": 2, "tools": [], "missing": 3}, "tool_use": {"v": 2},
                                   "impact_list": {"v": 2}, "investigation": "x", "data": [1], "notices": []}),
    "extras_empty_lists": _m({"limits": {}, "data": {"claims": [], "evidence_gate": {"missing_codes": []}},
                              "call_stats": {"v": 1, "tools": [], "opened": 0}, "investigation": {},
                              "impact_list": {"v": 1}}),
}
