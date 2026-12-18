"""`graph_resolve`・`graph_impact` の結果を 1 件あたりのバイト予算に収める最後の防衛線（`fit_to_bytes`）。
設計: docs/05-グラフ語彙.md §6「graph_impact のページ送り」
"""
from __future__ import annotations

from . import graph_coverage, graph_impact_view
from .graph_coverage import Coverage

# 削る一覧の欄 → 打ち切りの印の段・ページ送りの対象
_FIELD_STAGE = {"candidates": graph_coverage.STAGE_ANCHOR, "impact": graph_coverage.STAGE_IMPACT,
                "flow_candidates": graph_coverage.STAGE_FLOW, "related_documents": graph_coverage.STAGE_DOCS}
_FIELD_PART = {"impact": "impact", "flow_candidates": "flow", "related_documents": "related_documents"}


def _cap_coverage(result: dict, stage: str, dropped: int) -> dict:
    """`result["coverage"]` の写しへ `result_cap`（`stage`）を足し、`omitted` へ削った件数を加える（元が不明なら不明のまま）。"""
    cov = {**result["coverage"], "limits": [dict(x) for x in result["coverage"]["limits"]]} \
        if "coverage" in result else Coverage().as_dict()
    prev = 0 if cov["complete"] else cov["omitted"]
    graph_coverage.add_limit(cov, graph_coverage.KIND_RESULT_CAP, stage)
    cov["omitted"] = None if prev is None else prev + dropped
    return cov


def _resync_transfer(r: dict, part: str, total: int, returned: int) -> None:
    """末尾を削ったあとの `transfer` を、実際に返す件数に合わせる（`next_offset` が先頭からの連続した続きを指すように）。"""
    from .graph_tools import _transfer_info
    tr = r.get("transfer")
    if not isinstance(tr, dict):
        return
    tr = dict(tr)
    if tr.get("part") == part:
        tr.update(_transfer_info(part, total, tr.get("offset", 0), returned))
    else:
        others = dict(tr.get("other_parts") or {})
        others[part] = {"total": total, "returned": returned, "next_offset": returned}
        tr["other_parts"] = others
    tr["complete"] = False
    r["transfer"] = tr


def _total(r: dict, field: str, n: int) -> int:
    """削る前の一覧の総数（影響先は `count`・流れの候補は `flow_total`・それ以外は `transfer.total`、無ければ今の件数）。"""
    if field == "impact" and isinstance(r.get("count"), int):
        return r["count"]
    if field == "flow_candidates":
        return r.get("flow_total") or (r.get("summary") or {}).get("flow_total") or n
    tr = r.get("transfer") or {}
    return tr["total"] if tr.get("part") == _FIELD_PART.get(field) and isinstance(tr.get("total"), int) else n


def fit_to_bytes(result: dict, max_bytes: int):
    """結果が `max_bytes` を超えるとき、`coverage`・`start`・`error_code` などの固定欄を残して削って収める。戻り値は `(result, clipped)`。
    ① 要求された一覧でない関連資料・流れの候補を末尾から ② ファイルの先頭の行を後ろの影響先から ③ 辺の表のほかの経路の辺
    ④ 要求された一覧（`candidates`／`impact`／`flow_candidates`／`related_documents`）を末尾から。どの段でも辺の表を使う辺だけに詰め直す。
    収まらなければ `None`（呼び出し側が最終防衛線へ）。"""
    from .graph_tools import json_bytes
    field = next((f for f in ("candidates", "impact", "flow_candidates", "related_documents")
                  if isinstance(result.get(f), list)), None)
    if field is None:
        return None
    if json_bytes(result) <= max_bytes:
        return result, False
    start = (result.get("start") or {}).get("canonical_id")
    drop_extra = [False]

    def done(r: dict) -> bool:
        graph_impact_view.prune_table(r, start, drop_extra=drop_extra[0])
        r["truncated"] = True
        return json_bytes(r) <= max_bytes

    r = dict(result)
    for part in ("related_documents", "flow_candidates"):
        rows = r.get(part)
        if part == field or not isinstance(rows, list) or not rows:
            continue
        total = _total(r, part, len(rows)) if part == "flow_candidates" else None
        kept = list(rows)
        while kept:
            kept.pop()
            c = {**r, part: kept}
            if part == "related_documents":
                prev = r.get("related_documents_omitted", 0)
                c["related_documents_omitted"] = None if ("related_documents_omitted" in r and prev is None) \
                    else (prev or 0) + len(rows) - len(kept)
                if c["related_documents_omitted"] is not None:
                    _resync_transfer(c, "related_documents", len(kept) + c["related_documents_omitted"], len(kept))
                c["coverage"] = _cap_coverage(r, graph_coverage.STAGE_DOCS, 0)
            else:
                _resync_transfer(c, "flow", total, len(kept))
                c["coverage"] = _cap_coverage(r, graph_coverage.STAGE_FLOW, len(rows) - len(kept))
            if done(c):
                return c, True
        r = c
    for part in ("impact", "flow_candidates"):   # ② 先頭の行
        rows = list(r.get(part) or [])
        while graph_impact_view.strip_last_head(rows):
            r = {**r, part: list(rows)}
            c = dict(r)
            if done(c):
                return c, True
    drop_extra[0] = True   # ③ ほかの経路の辺
    r = dict(r)
    if done(r):
        return r, True
    kept = list(r[field])
    total = _total(r, field, len(kept))
    while True:   # ④ 要求された一覧
        c = {**r, field: kept}
        if field in _FIELD_PART:
            _resync_transfer(c, _FIELD_PART[field], total, len(kept))
        c["coverage"] = _cap_coverage(r, _FIELD_STAGE[field], len(r[field]) - len(kept))
        if done(c):
            return c, True
        if not kept:
            return None
        kept = kept[:-1]
