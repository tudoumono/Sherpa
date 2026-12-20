"""架空の保存結果を 1 問ずつ照合する。python -m scripts.bench.graph_evidence_eval case.json

JSON の start は正解の canonical_id、routes は影響先から起点への辺の配列のリスト。
各辺は edges と同じ from/to/type/doc/line、条件を照合するときは confirm/assumption も付ける。
graph_resolve は候補の応答、graph_impact は同一起点・同一世代の応答本体の配列。
入力例は tests/unit/test_graph_evidence_eval.py の case。要約ログや全件ファイルは対象外。
impact_transfer_complete は構造一覧の受信だけ。軽量表示・省略・ページ境界で辺が見えない場合も
unobserved とし、依存の不存在や実行時の条件成立は判定しない。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from sherpa.ingest.model import EDGE_TYPES
from sherpa.tool_call_log import graph_view, merge_impact_pages

STRUCTURE = EDGE_TYPES - {"DOCUMENTS", "FLOWS_TO"}


def _resolve(result: dict | None, start: str) -> str:
    if not result:
        return "missing"
    if result.get("error") or result.get("error_code"):
        return "error"
    candidates = result.get("candidates")
    if not isinstance(candidates, list):
        return "missing"
    if not graph_view("graph_resolve", result)["complete"]:
        return "incomplete"
    if not candidates:
        return "empty"
    if not any(c.get("canonical_id") == start for c in candidates):
        return "miss"
    return "ambiguous" if len(candidates) > 1 else "match"


def _start_status(pages: list[dict], start: str) -> str:
    if not pages:
        return "missing"
    if any(p.get("error") or p.get("error_code") for p in pages):
        return "error"
    if any(not p.get("start") for p in pages):
        return "incomplete"
    if any(p["start"].get("canonical_id") != start for p in pages):
        return "mismatch"
    if len(pages) > 1 and (len({p.get("generation") for p in pages}) != 1 or not pages[0].get("generation")):
        raise ValueError("generation の異なるページや世代不明のページは結合できません")
    return "match"


def _coverage(pages: list[dict]) -> dict:
    views = [{"tool": "graph_impact", **graph_view("graph_impact", p)} for p in pages]
    groups = merge_impact_pages([v for v in views if "page" in v])
    if len(groups) > 1:
        raise ValueError("探索条件の違うページは結合できません")
    explored = [p.get("exploration", {}).get("complete") for p in pages]
    complete = False if False in explored else (True if explored and all(explored) else None)
    unresolved = [v["unresolved"] for p, v in zip(pages, views)
                  if p.get("unresolved", {}).get("available") is True and "unresolved" in v]
    flow = [p["flow_candidates"] for p in pages if "flow_candidates" in p]
    return {
        "exploration_complete": complete,
        "impact_transfer_complete": groups[0]["transfer_complete"] if groups else None,
        "page_transfer_complete": [p.get("transfer", {}).get("complete") for p in pages],
        "edges_omitted": [p.get("edges_omitted", 0) for p in pages],
        "unresolved_min": max(unresolved, default=None),
        "flow_received": len({item["canonical_id"] for rows in flow for item in rows if "canonical_id" in item}) if flow else None,
    }


def _location(edge: dict) -> str:
    """表示上の重複判定とは分け、正解の原本位置を照合する。"""
    return json.dumps([edge.get(k) for k in ("from", "to", "type", "doc", "line")], ensure_ascii=False)


def _condition(edge: dict) -> tuple:
    return edge.get("confirm"), frozenset(edge.get("assumption", []))


def _matches(expected: dict, actual: dict) -> bool:
    return (("confirm" not in expected or expected["confirm"] == actual.get("confirm"))
            and ("assumption" not in expected or set(expected["assumption"]) == set(actual.get("assumption", []))))


def _route_keys(edges: list[dict], source: str, start: str) -> tuple[str, ...]:
    current = source
    for edge in edges:
        if edge["from"] != current or edge["type"] not in STRUCTURE:
            raise ValueError("構造の route の向きまたは種類が不正です")
        current = edge["to"]
    if not edges or current != start:
        raise ValueError("route が起点に届いていません")
    return tuple(map(_location, edges))


def _observations(pages: list[dict], start: str) -> tuple[set | None, dict, dict]:
    targets, representatives, table = set(), {}, {}
    received = False
    for page in pages:
        transfer = page.get("transfer", {})
        if transfer.get("part") != "impact":
            continue
        if transfer["returned"] != len(page["impact"]):
            raise ValueError("transfer.returned と保存された影響先の数が違います")
        received = True
        edges = page.get("edges", [])
        nodes = {start}
        for item in page["impact"]:
            if "canonical_id" not in item:
                continue
            targets.add(item["canonical_id"])
            if "route" not in item:
                continue
            refs = item["route"]
            if any(type(i) is not int or not 0 <= i < len(edges) for i in refs):
                raise ValueError("route の辺番号が不正です")
            route = [edges[i] for i in refs]
            keys = _route_keys(route, item["canonical_id"], start)
            representatives.setdefault((keys, tuple(map(_condition, route))), []).append(item)
            nodes.update(e["from"] for e in route)
        for edge in edges:
            if edge["type"] in STRUCTURE and edge["from"] in nodes and edge["to"] in nodes:
                table.setdefault(_location(edge), {})[_condition(edge)] = edge
    return targets if received else None, representatives, table


def _route_result(expected: list[dict], start: str, targets: set | None, representatives: dict, table: dict) -> dict:
    if not expected:
        raise ValueError("空の route は照合できません")
    source = expected[0]["from"]
    keys = _route_keys(expected, source, start)
    out = {"target_received": source in targets if targets is not None else None, "status": "unobserved", "conditions_match": None}
    if not out["target_received"] or not all(key in table for key in keys):
        return out
    actual = []
    for key, want in zip(keys, expected, strict=True):
        variants = list(table[key].values())
        matches = [v for v in variants if _matches(want, v)]
        if len(variants) > 1 and len(matches) != 1:
            if not matches:
                out["conditions_match"] = False
            return out
        actual.append((matches or variants)[0])
    items = representatives.get((keys, tuple(map(_condition, actual))), [])
    out["status"] = "representative" if items else "alternative"
    marks = {e.get("confirm") for e in actual}
    out["confirm"] = "conditional" if "conditional" in marks else ("confirmed" if "confirmed" in marks else None)
    out["assumption"] = sorted({a for e in actual for a in e.get("assumption", [])})
    checks = [_matches(want, got) for want, got in zip(expected, actual, strict=True)
              if "confirm" in want or "assumption" in want]
    if checks:
        conditional = {a for e in actual if e.get("confirm") == "conditional" for a in e.get("assumption", [])}
        for item in items:
            checks.append(item.get("confirm") == out["confirm"] and set(item.get("assumption", [])) == conditional)
        out["conditions_match"] = all(checks)
    return out


def evaluate(case: dict) -> dict:
    """候補の取得、起点の選択、構造の一覧と正解の各経路の到達を別々に返す。"""
    start = case["start"]
    pages = case.get("graph_impact", [])
    status = _start_status(pages, start)
    selected = pages if status == "match" else []
    observed = _observations(selected, start)
    return {
        "resolve": _resolve(case.get("graph_resolve"), start),
        "start": status,
        **_coverage(pages if status == "incomplete" else selected),
        "routes": [_route_result(route, start, *observed) for route in case["routes"]],
    }


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", type=Path)
    args = parser.parse_args(argv)
    print(json.dumps(evaluate(json.loads(args.case.read_text(encoding="utf-8"))), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
