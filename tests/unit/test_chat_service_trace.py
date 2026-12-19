"""実行イベントの保存上限、親子関係と保存時のバイト数。"""
from __future__ import annotations

import json
import logging

import pytest

from sherpa import chat_trace_cap as CT
from sherpa import exec_event as EE

# ---- _cap_trace_v2 の二段上限（純関数・DB 不要） ----

def _assert_dict_ids_match_keys(nodes: dict) -> None:
    for k, v in nodes.items():
        assert v["id"] == k, f"dict key {k!r} != node id {v['id']!r}"


def _assert_no_orphans(trace: list, *, allow_truncated: bool = False) -> None:
    """各ノードの `parent_id` の親が同じ trace 内にあること。honest failure 経路を検証するテストだけ
    `allow_truncated=True` で明示的に免除する（内容を見て検査を緩めない）。"""
    if allow_truncated:
        return
    ids = {n["id"] for n in trace}
    for n in trace:
        pid = n.get("parent_id")
        assert pid is None or pid in ids, f"orphan: {n['id']!r} が存在しない親 {pid!r} を参照"


def _v2_node(i, *, parent_id=None, kind="tool", agent_run_id=None, evidence_ids=None):
    return EE.build_event(f"n{i}", kind, f"label{i}", "d", "done",
                          parent_id=parent_id, agent_run_id=agent_run_id, evidence_ids=evidence_ids)


def _parent_child_nodes(n_pairs: int) -> dict:
    nodes = {}
    for i in range(n_pairs):
        nodes[f"p{i}"] = EE.build_event(f"p{i}", "agent", f"parent{i}", "d", "done")
        nodes[f"c{i}"] = EE.build_event(f"c{i}", "tool", f"child{i}", "d", "done", parent_id=f"p{i}")
    return nodes


def test_trace_bytes_matches_real_storage_serialization_not_sse():
    node = EE.build_event("n1", "tool", "検索テスト", "詳細な日本語のテキストです", "done")
    expected = len(json.dumps([node], ensure_ascii=True, default=str).encode("utf-8"))
    smaller_if_wrong = len(json.dumps([node], ensure_ascii=False, default=str).encode("utf-8"))
    assert CT._trace_bytes([node]) == expected
    assert expected > smaller_if_wrong


def test_cap_trace_v2_empty_passthrough_and_detail_truncation():
    assert CT._cap_trace_v2({}) is None
    nodes = {f"n{i}": _v2_node(i) for i in range(5)}
    _assert_dict_ids_match_keys(nodes)
    out = CT._cap_trace_v2(nodes)
    assert [n["id"] for n in out] == [f"n{i}" for i in range(5)]
    _assert_no_orphans(out)
    out = CT._cap_trace_v2({"n1": {**_v2_node(1), "detail": "x" * 500}})
    assert len(out[0]["detail"]) == CT._MAX_TRACE_DETAIL_CHARS


def test_cap_trace_v2_soft_cap_reserves_budget_for_the_aggregate_itself():
    n = CT._MAX_TRACE_NODES + 30
    nodes = {f"n{i}": _v2_node(i, kind="tool") for i in range(n)}
    _assert_dict_ids_match_keys(nodes)
    out = CT._cap_trace_v2(nodes)
    assert len(out) == CT._MAX_TRACE_NODES                    # 集約ノードも込みでちょうど上限
    summary = out[0]
    assert summary["id"].startswith("trace-omitted:") and summary["kind"] == "tool"
    assert summary["metrics"]["omitted_count"] == 31
    assert [x["id"] for x in out[1:]] == [f"n{i}" for i in range(31, n)]    # 末尾（最新）優先
    _assert_no_orphans(out)
    with pytest.raises(ValueError):                           # 集約 id は通常イベントとしては使えない
        EE.build_event(summary["id"], "tool", "l", "d", "done")


def test_cap_trace_v2_soft_cap_mixed_kind_aggregates_per_group():
    n = CT._MAX_TRACE_NODES + 10
    nodes = {f"n{i}": _v2_node(i, kind="think" if i % 2 == 0 else "tool") for i in range(n)}
    out = CT._cap_trace_v2(nodes)
    summaries = [x for x in out if x["id"].startswith("trace-omitted:")]
    assert len(summaries) == 2
    by_kind = {s["kind"]: s for s in summaries}
    assert by_kind["think"]["metrics"]["omitted_count"] == 6 and by_kind["tool"]["metrics"]["omitted_count"] == 6
    assert len(out) == CT._MAX_TRACE_NODES
    _assert_no_orphans(out)


@pytest.mark.parametrize("extra,omitted,kept_evidence,omitted_evidence", [
    (3, 4, 4, None),                                          # K 未満なら omitted_evidence_count は立たない
    (25, 26, CT._MAX_TRACE_AGGREGATE_EVIDENCE_IDS, 6),
])
def test_cap_trace_v2_evidence_ids_capped_with_omitted_count(extra, omitted, kept_evidence, omitted_evidence):
    n = CT._MAX_TRACE_NODES + extra
    nodes = {f"n{i}": _v2_node(i, evidence_ids=[f"ev-{i:03d}"]) for i in range(n)}
    out = CT._cap_trace_v2(nodes)
    summary = next(x for x in out if x["id"].startswith("trace-omitted:"))
    assert summary["metrics"]["omitted_count"] == omitted
    assert len(summary["evidence_ids"]) == kept_evidence
    assert summary["metrics"].get("omitted_evidence_count") == omitted_evidence
    _assert_no_orphans(out)


def test_cap_trace_v2_soft_cap_keeps_all_parents_up_to_hard_cap():
    n_parents = CT._MAX_TRACE_NODES + 5
    nodes = _parent_child_nodes(n_parents)
    _assert_dict_ids_match_keys(nodes)
    out = CT._cap_trace_v2(nodes)
    out_ids = {x["id"] for x in out}
    assert all(f"p{i}" in out_ids for i in range(n_parents))                # 親は全件生き残る
    summaries = [x for x in out if x["id"].startswith("trace-omitted:")]
    assert len(summaries) == n_parents
    assert {s["parent_id"] for s in summaries} == {f"p{i}" for i in range(n_parents)}
    assert len(out) == n_parents + len(summaries)
    _assert_no_orphans(out)


def test_cap_trace_v2_hard_cap_collapses_oldest_subtrees_no_orphans():
    nodes = _parent_child_nodes(250)
    out = CT._cap_trace_v2(nodes)
    assert len(out) == CT._MAX_TRACE_NODES_HARD
    assert len([n for n in out if n["id"].startswith("trace-subtree:")]) == 100
    assert not any(n.get("event_type") == "budget_limit_reached" for n in out)
    out_ids = {n["id"] for n in out}
    assert "p0" not in out_ids and not any(n.get("parent_id") == "p0" for n in out)    # 最古は畳まれる
    assert "p249" in out_ids and any(n.get("parent_id") == "p249" for n in out)        # 最新は残る
    _assert_no_orphans(out)
    assert [n["id"] for n in out] == [n["id"] for n in CT._cap_trace_v2(dict(nodes))]   # 決定的


def test_cap_trace_v2_byte_cap_collapses_even_singleton_subtrees():
    nodes = {}
    for i in range(5):
        n = EE.build_event(f"b{i}", "tool", f"label{i}", "d", "done")
        n["metrics"] = {"blob": "x" * 300_000}
        nodes[f"b{i}"] = n
    out = CT._cap_trace_v2(nodes)
    assert CT._trace_bytes(out) <= CT._MAX_TRACE_BYTES
    assert len(out) == 5
    assert [n for n in out if n["id"].startswith("trace-subtree:")]
    _assert_no_orphans(out)


def test_cap_trace_v2_budget_limit_reached_marker_when_hard_cap_unresolvable():
    n = 500
    nodes = {f"n{i}": EE.build_event(f"n{i}", "tool", f"label{i}", "d", "done", agent_run_id=f"run-{i}")
             for i in range(n)}
    out = CT._cap_trace_v2(nodes)
    assert len(out) == CT._MAX_TRACE_NODES_HARD
    assert out[0]["id"] == EE.BUDGET_LIMIT_REACHED_ID and out[0]["event_type"] == "budget_limit_reached"
    assert out[0]["metrics"]["omitted_count"] == n - (CT._MAX_TRACE_NODES_HARD - 1)
    assert CT._trace_bytes(out) <= CT._MAX_TRACE_BYTES
    _assert_no_orphans(out, allow_truncated=True)             # honest failure 経路そのもの


def test_budget_limit_truncate_converges_bytes_even_when_count_truncation_is_not_enough():
    nodes = {}
    for i in range(450):
        n = EE.build_event(f"n{i}", "tool", f"label{i}", "d", "done")
        if i >= 50:
            n["metrics"] = {"blob": "x" * 5000}
        nodes[f"n{i}"] = n
    age = {nid: i for i, nid in enumerate(nodes)}
    naive_kept = CT._order_by_age(nodes, age)[-(CT._MAX_TRACE_NODES_HARD - 1):]
    naive_out = [CT._budget_limit_marker(450 - len(naive_kept), 450)] + naive_kept
    assert CT._trace_bytes(naive_out) > CT._MAX_TRACE_BYTES        # 前提: 件数だけでは収まらない
    out = CT._budget_limit_truncate(nodes, age, original_total=450)
    assert CT._trace_bytes(out) <= CT._MAX_TRACE_BYTES
    assert out[0]["id"] == EE.BUDGET_LIMIT_REACHED_ID and len(out) <= CT._MAX_TRACE_NODES_HARD
    assert out[0]["metrics"]["omitted_count"] == 450 - (len(out) - 1)


def test_budget_limit_truncate_converges_to_minimal_kept_set_under_extreme_bloat():
    nodes = {f"n{i}": EE.build_event(f"n{i}", "tool", f"l{i}", "d", "done", metrics={"blob": "x" * 50_000})
             for i in range(60)}
    age = {nid: i for i, nid in enumerate(nodes)}
    out = CT._budget_limit_truncate(nodes, age, original_total=60)
    assert CT._trace_bytes(out) <= CT._MAX_TRACE_BYTES
    assert out[0]["id"] == EE.BUDGET_LIMIT_REACHED_ID and len(out) > 1


def test_budget_limit_truncate_falls_back_to_marker_alone_when_byte_budget_is_extremely_tight(monkeypatch):
    nodes = {f"n{i}": EE.build_event(f"n{i}", "tool", f"l{i}", "d", "done") for i in range(450)}
    age = {nid: i for i, nid in enumerate(nodes)}
    marker_alone_bytes = CT._trace_bytes([CT._budget_limit_marker(450, 450)])
    monkeypatch.setattr(CT, "_MAX_TRACE_BYTES", marker_alone_bytes + 50)
    out = CT._budget_limit_truncate(nodes, age, original_total=450)
    assert len(out) == 1 and out[0]["id"] == EE.BUDGET_LIMIT_REACHED_ID
    assert out[0]["metrics"]["omitted_count"] == 450
    assert CT._trace_bytes(out) <= CT._MAX_TRACE_BYTES


def test_cap_trace_v2_dangling_parent_id_is_normalized(caplog):
    n = CT._MAX_TRACE_NODES + 30
    nodes = {f"n{i}": _v2_node(i) for i in range(n)}
    nodes["n5"]["parent_id"] = "does-not-exist-in-this-set"
    with caplog.at_level(logging.WARNING, logger="sherpa"):
        out = CT._cap_trace_v2(nodes)                                   # クラッシュしない
    assert any("親なしへ正規化" in r.getMessage() for r in caplog.records)
    _assert_no_orphans(out)

    # 生き残った実ノード自身の parent_id も書き換わる（保護対象＝他ノードの親のケース）
    victim = "ghost-parent-victim"
    nodes = {victim: EE.build_event(victim, "tool", "l", "d", "done", parent_id="does-not-exist"),
             "child-of-victim": EE.build_event("child-of-victim", "tool", "l2", "d", "done", parent_id=victim)}
    out = CT._cap_trace_v2(nodes)
    assert {n["id"]: n for n in out}[victim]["parent_id"] is None
    _assert_no_orphans(out)

    # ソフト上限未満の高速経路でも正規化は必ず通る
    out = CT._cap_trace_v2({"only-one": EE.build_event("only-one", "tool", "l", "d", "done", parent_id="ghost")})
    assert len(out) == 1 and out[0]["parent_id"] is None


def test_group_and_subtree_ids_are_full_sha1_and_distinguish_none():
    g1, g2 = CT._group_id(None, "tool", "main"), CT._group_id("root", "tool", None)
    assert g1 != g2 and g1.startswith("trace-omitted:") and g2.startswith("trace-omitted:")
    assert len(g1.split(":", 1)[1]) == 40 and len(g2.split(":", 1)[1]) == 40
    assert CT._group_id(None, "tool", "main") == g1
    sid = CT._subtree_id("some-root-id")
    assert sid.startswith("trace-subtree:") and len(sid.split(":", 1)[1]) == 40


def test_reserved_id_namespaces_are_enforced():
    for bad_id in ("trace-omitted:" + "0" * 40, "trace-subtree:" + "0" * 40, EE.BUDGET_LIMIT_REACHED_ID):
        with pytest.raises(ValueError):
            EE.build_event(bad_id, "tool", "l", "d", "done")
    with pytest.raises(ValueError):
        EE._build_reserved_event("not-a-reserved-id", "tool", "l", "d", "done")


def test_assert_no_orphans_helper_detects_orphans_unless_explicitly_allowed():
    broken = [{"id": "a", "parent_id": "does-not-exist"}]
    with pytest.raises(AssertionError):
        _assert_no_orphans(broken)
    _assert_no_orphans(broken, allow_truncated=True)
