"""`graph_impact` の 1 ページの形を小さくする部品（辺の表・関連資料の資料ごとのまとめ・ファイルの先頭の行）。
設計: docs/05-グラフ語彙.md §6「graph_impact のページ送り」

- 影響先の経路は辺の表 `edges` の番号の並び `route` で返し、同じ辺はページの中で 1 回だけ書く。
- 表には、ページの影響先・経路のノードどうしの構造の辺のうち、代表の経路に無い辺（ほかにもある経路）も件数の上限まで足す。
"""
from __future__ import annotations

import json

# 影響先ごとに添えるファイルの先頭の行数と大きさの上限（バイト）。
HEAD_LINES = 4
HEAD_MAX_BYTES = 300
# ファイルの先頭を読む関数が「期限で読むのをやめた」ことを返す印。
HEAD_STOPPED = "\x00head-stopped"
# 関連資料の 1 行に載せる言及の数の上限（超える資料は同じ資料の行を続けて分ける＝ページ送りで最後まで取れる）。
RELATED_MENTIONS_PER_ROW = 10
# 代表の経路に無い辺を表に足す数の上限（ページの影響先の数の倍）。
EXTRA_EDGES_PER_ITEM = 2

_STRUCTURE_FIELDS = ("from", "to", "type", "doc", "line", "confirm", "assumption")
TABLE_PARTS = ("impact", "flow_candidates")


def edge_key(e: dict) -> str:
    return json.dumps(e, ensure_ascii=False, sort_keys=True)


def _structure_key(e: dict) -> str:
    """根拠の付かない追加辺だけは、代表辺の構造と条件に照らして重複を除く。"""
    return edge_key({k: e[k] for k in _STRUCTURE_FIELDS if k in e})


def edge_entry(route_edge: dict, evidence: dict | None) -> dict:
    """代表の経路の辺 1 本と、その辺の根拠を 1 つの表の行にする。根拠の資料・行が辺と同じものは省く。"""
    out = dict(route_edge)
    for k in ("via", "rule", "assumption"):
        if evidence and k in evidence and k not in out:
            out[k] = evidence[k]
    sources = (evidence or {}).get("sources")
    if isinstance(sources, list):
        kept = []
        for src in sources:
            if not isinstance(src, dict):
                continue
            src = {k: v for k, v in src.items()
                   if not ((k in ("doc_id", "file") and v == out.get("doc")) or (k == "line" and v == out.get("line")))}
            if any(out.get(k) != v for k, v in src.items()):
                kept.append(src)
        if kept:
            out["sources"] = kept
    if (evidence or {}).get("sources_overflow_count"):
        out["sources_overflow_count"] = evidence["sources_overflow_count"]
    return out


def apply_table(res: dict, start_cid: str, extra_edges: list) -> None:
    """ページの影響先・流れの候補の `_edges` を辺の表 `edges` へ移し、各要素の `route` を表の番号の並びにする。
    ① 経路の辺を表へ（同じ辺は 1 回）② 表のノードどうしの代表でない辺を上限まで足す（超えた数は `edges_omitted`）。"""
    table: list = []
    index: dict = {}

    def idx(e: dict) -> int:
        k = edge_key(e)
        if k not in index:
            index[k] = len(table)
            table.append(e)
        return index[k]

    count = 0
    for part in TABLE_PARTS:
        items = res.get(part)
        if not isinstance(items, list):
            continue
        out = []
        for it in items:
            if isinstance(it, dict) and "_edges" in it:
                it = {k: v for k, v in it.items() if k != "_edges"} | {"route": [idx(e) for e in it["_edges"]]}
                count += 1
            out.append(it)
        res[part] = out
    if not table:
        return
    nodes = {start_cid} | {e["from"] for e in table} | {e["to"] for e in table}
    structures = {_structure_key(e) for e in table}
    room = EXTRA_EDGES_PER_ITEM * count
    omitted = 0
    for e in extra_edges:
        if e["from"] not in nodes or e["to"] not in nodes:
            continue
        key = _structure_key(e)
        if key in structures:
            continue
        if room <= 0:
            omitted += 1
            continue
        structures.add(key)
        idx(e)
        room -= 1
    res["edges"] = table
    if omitted:
        res["edges_omitted"] = omitted


def prune_table(res: dict, start_cid, drop_extra: bool = False) -> None:
    """辺の表 `edges` を、残っている要素の `route` が使う辺（と、`drop_extra` でなければ表のノードどうしのほかの経路の辺）だけに詰め直し、
    `route` の番号を付け直す。`drop_extra` で落としたほかの経路の辺の数は `edges_omitted` に足す。"""
    table = res.get("edges")
    if not isinstance(table, list):
        return
    used: set = set()
    for part in TABLE_PARTS:
        for it in res.get(part) or []:
            if isinstance(it, dict):
                used.update(i for i in it.get("route") or [] if isinstance(i, int) and 0 <= i < len(table))
    nodes = {start_cid} | {table[i][k] for i in used for k in ("from", "to")}
    nodes |= {it.get("canonical_id") for part in TABLE_PARTS for it in res.get(part) or [] if isinstance(it, dict)}
    keep = [i for i, e in enumerate(table)
            if i in used or (not drop_extra and e.get("from") in nodes and e.get("to") in nodes)]
    if drop_extra:
        dropped = sum(1 for i, e in enumerate(table) if i not in used and e.get("from") in nodes and e.get("to") in nodes)
        if dropped:
            res["edges_omitted"] = (res.get("edges_omitted") or 0) + dropped
    remap = {old: new for new, old in enumerate(keep)}
    for part in TABLE_PARTS:
        if isinstance(res.get(part), list):
            res[part] = [{**it, "route": [remap[i] for i in it["route"] if i in remap]}
                         if isinstance(it, dict) and isinstance(it.get("route"), list) else it for it in res[part]]
    if keep:
        res["edges"] = [table[i] for i in keep]
    else:
        res.pop("edges", None)


def strip_last_head(items: list) -> bool:
    """後ろの要素から 1 件、ファイルの先頭の行 `head` を外す（写しに置き換える）。外したら真。"""
    for i in range(len(items) - 1, -1, -1):
        if isinstance(items[i], dict) and "head" in items[i]:
            items[i] = {k: v for k, v in items[i].items() if k != "head"}
            return True
    return False


def group_related(docs: list) -> list:
    """「資料 × 影響先」の組の関連資料を、資料ごとの行（指している影響先の並び `mentions`）へまとめる（資料のパスの順）。
    言及が `RELATED_MENTIONS_PER_ROW` を超える資料は、同じ資料の行を続けて分ける（言及の数はまとめる前の組の数と同じ）。"""
    by_doc: dict = {}
    for d in docs:
        row = by_doc.setdefault(d["canonical_id"], {"canonical_id": d["canonical_id"], "name": d["name"],
                                                     "path": d["path"], "mentions": []})
        m = {"target": d["target"]["name"], "target_id": d["target"]["canonical_id"],
             **{k: d[k] for k in ("via", "line") if d.get(k) is not None}}
        if m not in row["mentions"]:
            row["mentions"].append(m)
    rows = []
    for row in sorted(by_doc.values(), key=lambda r: (r["path"] or "", r["canonical_id"])):
        mentions = row["mentions"]
        for i in range(0, len(mentions), RELATED_MENTIONS_PER_ROW):
            rows.append({**row, "mentions": mentions[i:i + RELATED_MENTIONS_PER_ROW]})
    return rows


def clip_head(text: str | None) -> str | None:
    """ファイルの先頭を `HEAD_LINES` 行・`HEAD_MAX_BYTES` バイトまでにする（空なら None）。"""
    if not text:
        return None
    head = "\n".join(text.split("\n")[:HEAD_LINES]).rstrip()
    raw = head.encode("utf-8")
    if len(raw) > HEAD_MAX_BYTES:
        head = raw[:HEAD_MAX_BYTES].decode("utf-8", "ignore")
    return head or None
