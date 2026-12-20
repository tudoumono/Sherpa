"""連続会話の測定結果を、会話単位の累計と単発の記録の両方で検算する。"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path


def _cost(turn, previous):
    record = turn["reconcile"]["record"]
    metrics = turn["metrics"]
    actual = {"input_tokens": record["input_all"], "api_rounds_total": record["rounds_all"],
              "tool_calls_total": record["tools"] + record["shell"]}
    if (record["bad_lines"] or any(m["source"] != "turn_metrics" for m in turn["reconcile"]["mismatches"])
            or turn["status"] != "answer" or metrics["completion"] != "complete"):
        raise ValueError("記録が不完全です")
    for name, value in actual.items():
        if value - previous.get(name, 0) != metrics[name]:
            raise ValueError(f"{turn['qid']} の会話記録と {name} が一致しません")
    previous.update(actual)
    return {k: metrics[k] for k in (*actual, "cached_input_tokens", "output_tokens", "compactions_total")}


def _locations(calls):
    for call in calls:
        if call["status"] != "ok" or call.get("outer_clipped"):
            continue
        facts = call.get("facts") or {}
        for hit in facts.get("got", []):
            doc = hit.get("doc")
            loc = hit.get("r") or hit.get("loc")
            if doc and loc and not hit.get("part") and doc in facts.get("read", []):
                yield doc, str(loc)


def measure(turns, calls_by_id):
    """calls_by_id は質問 ID ごとの MCP 呼び出し記録。本文・名称は集計結果に残さない。"""
    previous, seen, rows = {}, {}, []
    for t in turns:
        qid, cid = t["qid"], t["conversation_id"]
        if not cid or qid not in calls_by_id or any(x["qid"] == qid for x in rows):
            raise ValueError("会話番号、質問 ID または道具の記録が不正です")
        usage = _cost(t, previous.setdefault(cid, {}))
        calls = calls_by_id[qid]
        counts = Counter(call["tool"] for call in calls)
        total = Counter(t["reconcile"]["record"]["sherpa"])
        if counts + sum((Counter(r["tools"]) for r in rows if r["conversation_id"] == cid), Counter()) != total:
            raise ValueError(f"{qid} の道具の利用記録が一致しません")
        known = seen.setdefault(cid, set())
        locations = set(_locations(calls))
        rows.append({"qid": qid, "conversation_id": cid, **usage, "seconds": t["times"]["final"],
                     "tools": dict(counts), "positions": len(locations), "repeat": len(locations & known)})
        known.update(locations)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("result", type=Path)
    parser.add_argument("calls", type=Path)
    args = parser.parse_args()
    turns = json.loads(args.result.read_text(encoding="utf-8"))["turns"]
    print(json.dumps(measure(turns, json.loads(args.calls.read_text(encoding="utf-8"))), ensure_ascii=False))


if __name__ == "__main__":
    main()
