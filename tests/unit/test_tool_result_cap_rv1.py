"""道具の結果の大きさ・無い資料の一覧・graph の小さくした形の、敵対レビュー 1 巡目の指摘の再現の試験。

Neo4j は使わない（探索の結果だけを固定の結果に差し替える）。取り込みの台帳（DB）は `doc_ledger.listing_documents` を差し替える。
"""
from __future__ import annotations

import json
import os
import types

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")
from test_graph_impact_paging import env
from test_graph_impact_view import graph

from sherpa import doc_ledger, graph_tools, mcp_result_clip, scope_infer, scope_sel
from sherpa.parts.read import listing
from sherpa.parts.read.kb_tools import graph_run, missing_doc

_LONG = "とても長いフォルダの名前" * 6


def _bytes(v) -> int:
    return len(json.dumps(v, ensure_ascii=False).encode("utf-8"))


# ---- list_docs と after_ingest（指摘 1）----

def _after(n: int) -> list:
    return [{"rel_path": f"4期/{_LONG}/後から置いた資料_{i:03d}.md", "doctype": "設計書", "size": 10,
             "modified": "2026-12-16T00:00:00Z"} for i in range(n)]


def test_list_docs_trims_after_ingest_when_the_ledger_page_is_empty():
    result = {"count": 0, "offset": 0, "docs": [], "truncated": False, "next_offset": None,
              "after_ingest": _after(50), "after_ingest_notice": "後から置かれた資料"}
    assert listing.fit_list_docs(result, 11_000)
    assert _bytes(result) <= 11_000 and result["after_ingest_truncated"] is True
    assert result["after_ingest_count"] == 50 and 0 < len(result["after_ingest"]) < 50


def test_list_docs_keeps_its_docs_and_trims_after_ingest_first():
    docs = [{"rel_path": f"4期/{_LONG}/資料_{i:03d}.md", "doctype": "設計書", "state": "ready"} for i in range(5)]
    result = {"count": 5, "offset": 0, "docs": docs, "truncated": False, "next_offset": None, "after_ingest": _after(50)}
    listing.fit_list_docs(result, 11_000)
    assert "error" not in result and result["docs"] == docs and result["after_ingest_count"] == 50


def test_the_outer_clip_keeps_list_docs_within_the_budget():
    result = {"count": 0, "offset": 0, "docs": [], "truncated": False, "next_offset": None, "after_ingest": _after(50)}
    out, clipped = mcp_result_clip._clip_tool_result(result, "list_docs", {}, max_bytes=11_000)
    assert clipped and _bytes(out) <= 11_000 and out["after_ingest_count"] == 50


# ---- same_folder（指摘 2・5・6）----

def _listing(rows, monkeypatch, calls=None, unavailable=False):
    """取り込みの台帳（DB）の行を差し替える。`unavailable` は台帳を読めないとき。"""
    def fake(world, *, prefixes=None, deadline):
        if calls is not None:
            calls.append(prefixes)
        return None if unavailable else rows
    monkeypatch.setattr(doc_ledger, "ledger_rows", fake)


def _row(name):
    return {"name": name, "doctype": "設計書", "branch": "document", "status": "ready"}


def test_same_folder_counts_every_direct_doc_and_folder_even_past_500_rows(monkeypatch):
    rows = [_row(f"4期/新/大きい/x{i:04d}.md") for i in range(600)] + [_row(f"4期/新/資料{i}.md") for i in range(3)] \
        + [_row("4期/新/別/y.md")]   # 名前の順で、直下の資料と 2 つ目のフォルダは 500 件より後ろ
    _listing(rows, monkeypatch)
    got = missing_doc.invalid_doc_result("v1", "4期/新/無い.md", scope_sel.ALL, None, deadline=None)["same_folder"]
    assert (got["count"], got["folder_count"]) == (3, 2)
    assert got["docs"] == ["4期/新/資料0.md", "4期/新/資料1.md", "4期/新/資料2.md"]


def test_no_same_folder_when_the_ledger_is_unavailable_instead_of_a_wrong_zero(monkeypatch):
    _listing([], monkeypatch, unavailable=True)
    assert missing_doc.invalid_doc_result("v1", "4期/新/無い.md", scope_sel.ALL, None, deadline=None) == {
        "error": missing_doc.INVALID_DOC_MESSAGE}


def test_same_folder_is_bounded_in_bytes_and_keeps_the_totals(monkeypatch):
    rows = [_row(f"4期/新/{_LONG}{i:02d}.md") for i in range(40)] + [_row(f"4期/新/{_LONG}{i:02d}/a.md") for i in range(40)]
    _listing(rows, monkeypatch)
    got = missing_doc.invalid_doc_result("v1", "4期/新/無い.md", scope_sel.ALL, None, deadline=None)["same_folder"]
    assert _bytes(got) <= missing_doc.SAME_FOLDER_MAX_BYTES
    assert (got["count"], got["folder_count"]) == (40, 40) and got["truncated"] is True


def test_same_folder_is_never_given_for_names_that_would_be_hidden(monkeypatch):
    calls: list = []
    _listing([_row("4期/03_開発/01_ソース/a.cbl")], monkeypatch, calls)
    for doc_id, layer in (("4期/03_開発/01_ソース/無い.env", None), ("4期/03_開発/01_ソース/credentials_x.md", None),
                          ("4期/.git/無い.md", None), ("4期/03_開発/01_ソース/_重要度.txt", None),
                          ("4期/03_開発/01_ソース/無い.cbl", "docs")):
        assert missing_doc.invalid_doc_result("v1", doc_id, scope_sel.ALL, layer, deadline=None) == {"error": missing_doc.INVALID_DOC_MESSAGE}, doc_id
    assert calls == []


# ---- graph_impact の head（指摘 3）----

def test_the_head_reader_does_not_build_a_folder_listing_for_missing_files(monkeypatch):
    seen = []
    monkeypatch.setattr(missing_doc, "invalid_doc_result", lambda *a, **k: seen.append(a) or {"error": "x"})
    assert graph_run._head_reader("v1", scope_sel.ALL, None)("4期/03_開発/01_ソース/無い.cbl") is None
    assert seen == []


def test_heads_are_read_only_for_items_on_the_page(env):
    read = []
    res = graph_tools.run("graph_impact", {"canonical_id": "c0"}, "w", None, max_bytes=4000,
                          head_of=lambda p: read.append(p) or "先頭")
    assert 0 < len(res["impact"]) < 50
    assert len(read) == len(res["impact"])


def test_heads_stop_at_the_deadline_and_say_so(env):
    res = graph_tools.run("graph_impact", {"canonical_id": "c0"}, "w", None, max_bytes=65536,
                          head_of=lambda p: graph_run.HEAD_STOPPED)
    assert res["heads_incomplete"] is True and all("head" not in it for it in res["impact"])


# ---- 関連資料の言及（指摘 4）----

def test_every_mention_of_a_heavily_mentioned_doc_reaches_the_model(graph, monkeypatch):
    from sherpa.ingest import world_neo4j as WN
    pairs = [{"canonical_id": "d1", "name": "設計", "path": f"docs/{_LONG}.md", "via": "mention", "line": n,
              "target": {"canonical_id": f"t{n:03d}", "name": f"対象の部品の名前_{n:03d}"}, "_target_path": "top/x.cbl"}
             for n in range(80)]
    monkeypatch.setattr(WN, "world_related_documents", lambda *a, **k: [dict(p) for p in pairs])
    budget = mcp_result_clip.result_budget("graph_impact", {"canonical_id": "c0"}) or 10_700
    got, offset, token = [], 0, None
    first = graph_tools.run("graph_impact", {"canonical_id": "c0"}, "w", None, max_bytes=budget)
    got += [m for r in first["related_documents"] for m in r["mentions"]]
    assert all(r.get("item_slimmed") != "route" for r in first["related_documents"])
    other = first["transfer"].get("other_parts", {}).get("related_documents")
    offset, token = (other or {}).get("next_offset"), first["generation"]
    while offset is not None:
        page = graph_tools.run("graph_impact", {"canonical_id": "c0", "part": "related_documents", "offset": offset,
                                                "generation": token}, "w", None, max_bytes=budget)
        got += [m for r in page["related_documents"] for m in r["mentions"]]
        offset = page["transfer"]["next_offset"]
    assert sorted(m["line"] for m in got) == list(range(80))


# ---- graph_neighbors の未確認の辺（指摘 7）----

def test_unverified_mentions_are_counted(monkeypatch):
    from sherpa import lens_service
    from sherpa import mcp_server as M
    card = {"name": "BILLGEN", "label": "Module", "category": "プログラム", "role": "実装", "distance": 1, "path": [],
            "evidence": {"grep": [], "edges": [
                {"type": "INVOKES", "from": "BILLGEN", "to": "TAXCALC", "doc": "4期/03_開発/01_ソース/BILLGEN.cbl"},
                {"type": "DOCUMENTS", "from": "設計", "to": "BILLGEN", "doc": "4期/無い設計書.md", "line": 4}]}}
    monkeypatch.setattr(lens_service, "neighbor_cards", lambda world, term, sp=None, **kw: [dict(card)])
    resp = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "graph_neighbors", "arguments": {"name": "BILLGEN"}}})
    body = json.loads(resp["result"]["content"][0]["text"])
    marked = sum(1 for v in body["neighbors"] for e in [*v["edges"], *v.get("mentions", [])] if e.get("unverified"))
    assert marked == 1 and body["unverified"]["edges"] == marked


# ---- 最後の防衛線（指摘 8）----

def test_fit_to_bytes_drops_heads_and_unused_edges_and_keeps_routes_valid(graph):
    res = graph_tools.run("graph_impact", {"canonical_id": "c0"}, "w", None, head_of=lambda p: "先頭の行\n" * 3)
    small = graph_tools.json_bytes(res) - 200
    fitted, clipped = graph_tools.fit_to_bytes(res, small)
    assert clipped and graph_tools.json_bytes(fitted) <= small
    used = sorted({i for part in ("impact", "flow_candidates") for it in fitted.get(part) or [] for i in it["route"]})
    assert used == list(range(len(used))) and len(fitted["edges"]) >= len(used)
    nodes = {"c0"} | {fitted["edges"][i][k] for i in used for k in ("from", "to")}
    assert all(e["from"] in nodes and e["to"] in nodes for e in fitted["edges"])


def test_fit_to_bytes_handles_the_flow_and_related_documents_parts():
    flow = {"start": {"canonical_id": "c0"}, "count": 3, "flow_total": 30, "generation": "g",
            "flow_candidates": [{"canonical_id": f"f{i}", "name": "x" * 200} for i in range(30)],
            "transfer": {"part": "flow", "total": 30, "offset": 0, "returned": 30, "next_offset": None,
                         "has_more": False, "complete": True}, "coverage": {"complete": True, "limits": [], "omitted": 0}}
    fitted, _ = graph_tools.fit_to_bytes(flow, 2000)
    assert graph_tools.json_bytes(fitted) <= 2000 and fitted["transfer"]["next_offset"] == len(fitted["flow_candidates"])
    docs = {**flow, "related_documents": [{"canonical_id": f"d{i}", "path": "p" * 200, "mentions": []} for i in range(30)]}
    docs.pop("flow_candidates")
    docs["transfer"] = {**flow["transfer"], "part": "related_documents"}
    fitted, _ = graph_tools.fit_to_bytes(docs, 2000)
    assert graph_tools.json_bytes(fitted) <= 2000 and fitted["transfer"]["next_offset"] == len(fitted["related_documents"])


def test_list_docs_preserves_largest_fitting_prefix_and_original_count():
    extra = _after(50)
    base = {"count": 0, "offset": 0, "docs": [], "truncated": False, "next_offset": None,
            "after_ingest_count": 72, "after_ingest_truncated": True}
    for n in (0, 1, 7, 49):
        target = dict(base, after_ingest=extra[:n])
        result = dict(base, after_ingest=extra)
        assert listing.fit_list_docs(result, _bytes(target))
        assert result == target
