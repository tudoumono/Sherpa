"""共有する根拠・主張・照合結果を許可した項目だけで再構築する。"""
from __future__ import annotations

import math

from ... import citations as citations_mod
from ...ingest import importance

_EVIDENCE_PACKET_STR_FIELDS = ("task_id", "investigation_status", "summary", "stop_reason", "next_action")
_EVIDENCE_PACKET_INT_FIELDS = ("candidates_seen", "candidates_inspected", "evidence_selected")
_EVIDENCE_ITEM_STR_FIELDS = ("evidence_id", "source_type", "source_path", "verification_method")
# 主張（`data.claims[]`）の共有用 allowlist フィールド（`evidence_refs` は `ev-N` 等の参照文字列のみ）。
_CLAIM_STR_FIELDS = ("id", "status", "text", "reason", "reason_code")
_LOCATOR_PART_MAX = 200

# bbox の要素上限（巨大値による表示崩れ防止）。
_LOCATOR_BBOX_ABS_MAX = citations_mod._LOCATOR_NUMBER_MAX


def _safe_locator(loc) -> dict | None:
    """`source_span` が構造化 locator（`sherpa/ingest/evidence_ir.py::Locator` 由来）のときの allowlist 再構築。
    既知キー（`page`/`slide`/`sheet`/`cell_range`/`part`/`object_id`/`bbox`）と既知の値型だけを通し、`extension` は通さない。検証は citations.py の `_clean_locator_field`/`_clean_locator_number` を再利用する。`bbox` は数値4要素・有限・絶対値上限まで。未知キー・型不一致はキーごと落とし、有効なキーが無ければ None。
    """
    if not isinstance(loc, dict):
        return None
    out = {}
    for k in ("page", "slide"):
        v = citations_mod._clean_locator_number(loc.get(k))
        if v is not None:
            out[k] = v
    for k in ("sheet", "cell_range"):
        v = citations_mod._clean_locator_field(loc.get(k))
        if v is not None:
            out[k] = v
    part = citations_mod._clean_locator_field(loc.get("part"), limit=_LOCATOR_PART_MAX)
    if part is not None:
        out["part"] = part
    object_id = loc.get("object_id")
    if isinstance(object_id, bool):
        pass  # bool は int のサブクラスのため先に弾く。
    elif isinstance(object_id, str):
        v = citations_mod._clean_locator_field(object_id, limit=_LOCATOR_PART_MAX)
        if v is not None:
            out["object_id"] = v
    elif isinstance(object_id, int):
        v = citations_mod._clean_locator_number(object_id)
        if v is not None:
            out["object_id"] = v
    bbox = loc.get("bbox")
    if (isinstance(bbox, (list, tuple)) and len(bbox) == 4
            and all(_valid_bbox_component(x) for x in bbox)):
        out["bbox"] = list(bbox)
    return out or None


def _valid_bbox_component(x) -> bool:
    """bbox 1要素の検証。巨大整数で `math.isfinite` が `OverflowError` を出さないよう、絶対値の上限比較を先に行う。"""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return False
    if abs(x) > _LOCATOR_BBOX_ABS_MAX:
        return False
    return not isinstance(x, float) or math.isfinite(x)


def _safe_share_list_meta(lm) -> dict | None:
    """list_docs 集計 Evidence の `list_meta`（総件数・条件・列挙範囲）の共有用 allowlist（既知フィールド・既知の型のみ）。"""
    if not isinstance(lm, dict):
        return None
    out = {}
    for k in ("count", "shown"):
        v = lm.get(k)
        if isinstance(v, int) and not isinstance(v, bool):
            out[k] = v
    for k in ("prefix", "pattern", "doctype", "state"):
        v = lm.get(k)
        if isinstance(v, str):
            out[k] = v
    return out or None


def _safe_share_card_meta(cm) -> dict | None:
    """graph カード Evidence の `card_meta`（対象名・関係・カテゴリ・経路）の共有用 allowlist。"""
    if not isinstance(cm, dict):
        return None
    out = {}
    for k in ("name", "role", "category"):
        v = cm.get(k)
        if isinstance(v, str):
            out[k] = v
    path = cm.get("path")
    if isinstance(path, list) and all(isinstance(p, str) for p in path):
        out["path"] = list(path)
    edges = cm.get("edges")
    if isinstance(edges, list) and all(isinstance(e, str) for e in edges):
        out["edges"] = list(edges)
    return out or None


def _safe_evidence_item(e: dict) -> dict:
    """Evidence Packet の `evidence[]` 1件を型検証しながら再構築する。
    文字列フィールドは str のみ、`used` は厳密に bool のときだけ通す。`source_span` は行番号2要素または構造化 locator のどちらかで、それ以外の形はキーごと落とす。
    `matched_doc_ids`（str のリスト）・`list_meta`・`card_meta` は型検証済みの形で保持する。`source_path`/`matched_doc_ids` は重要度設定ファイルを指す doc_id を出さない。
    """
    out = {}
    for k in _EVIDENCE_ITEM_STR_FIELDS:
        if k in e and (e[k] is None or isinstance(e[k], str)):
            v = e[k]
            if k == "source_path" and isinstance(v, str) and importance.is_importance_control_path(v):
                v = None
            out[k] = v
    if "used" in e and isinstance(e["used"], bool):
        out["used"] = e["used"]
    if "source_span" in e:
        span = e["source_span"]
        if span is None:
            out["source_span"] = None
        elif (isinstance(span, (list, tuple)) and len(span) == 2
              and all(x is None or (isinstance(x, int) and not isinstance(x, bool)) for x in span)):
            out["source_span"] = list(span)
        else:
            loc = _safe_locator(span)
            if loc is not None:
                out["source_span"] = loc
    matched = e.get("matched_doc_ids")
    if isinstance(matched, list) and all(isinstance(d, str) for d in matched):
        out["matched_doc_ids"] = [d for d in matched if not importance.is_importance_control_path(d)]
        lm = _safe_share_list_meta(e.get("list_meta"))
        if lm is not None:
            out["list_meta"] = lm
        cm = _safe_share_card_meta(e.get("card_meta"))
        if cm is not None:
            out["card_meta"] = cm
    return out


def _safe_claim(c) -> dict | None:
    """主張1件（`data.claims[]`）を既知フィールド・既知の型のみで再構築する。`id`/`status`/`text` を欠く・型が合わなければ None（行ごと落とす）。"""
    if not isinstance(c, dict):
        return None
    out = {}
    for k in _CLAIM_STR_FIELDS:
        if isinstance(c.get(k), str):
            out[k] = c[k]
    if not {"id", "status", "text"} <= out.keys():
        return None
    refs = c.get("evidence_refs")
    if isinstance(refs, list) and all(isinstance(r, str) for r in refs):
        out["evidence_refs"] = refs
    # 根拠種別が未申告（None）ならキーごと落とす。
    kinds = c.get("evidence_kinds")
    if isinstance(kinds, list) and all(isinstance(k, str) for k in kinds):
        out["evidence_kinds"] = kinds
    return out


_RECON_VERDICTS = ("match", "mismatch", "spec_missing", "source_missing", "unverified")


def _safe_reconciliation_side(side) -> dict:
    """照らし合わせの片側（`{text, doc_id?, loc?, line?, line_end?, also?}`）を既知の形だけで再構築する。重要度設定ファイルを指す参照は落とす。"""
    out = {"text": side["text"] if isinstance(side, dict) and isinstance(side.get("text"), str) else ""}
    out.update(_safe_reconciliation_ref(side))
    also = side.get("also") if isinstance(side, dict) and "doc_id" in out else None
    if isinstance(also, list):
        kept = [x for x in (_safe_reconciliation_ref(e) for e in also[:4]) if x]
        if kept:
            out["also"] = kept
    return out


def _safe_reconciliation_ref(ref) -> dict:
    """照らし合わせの参照 1 件（`{doc_id, loc?, line?, line_end?}`）を既知の欄だけで作り直す。資料が無い・重要度設定ファイルなら空。"""
    if not isinstance(ref, dict) or not isinstance(ref.get("doc_id"), str) or not ref["doc_id"] \
            or importance.is_importance_control_path(ref["doc_id"]):
        return {}
    out = {"doc_id": ref["doc_id"]}
    loc = ref.get("loc")
    if isinstance(loc, str) and loc:
        out["loc"] = loc[:120]
    line = ref.get("line")
    if isinstance(line, int) and not isinstance(line, bool) and line > 0:
        out["line"] = line
        end = ref.get("line_end")
        if isinstance(end, int) and not isinstance(end, bool) and end > line:
            out["line_end"] = end
    return out


def _safe_reconciliation_row(r) -> dict | None:
    """設計書とソースの照らし合わせ1行（`data.reconciliation[]`）を既知フィールドだけで再構築する。`item`／`verdict` が合わなければ None（行ごと落とす）。"""
    if not isinstance(r, dict) or not isinstance(r.get("item"), str) or r.get("verdict") not in _RECON_VERDICTS:
        return None
    return {"item": r["item"], "verdict": r["verdict"],
            "spec": _safe_reconciliation_side(r.get("spec")), "source": _safe_reconciliation_side(r.get("source"))}


def _safe_evidence_packet(packet):
    """Evidence Packet を既知フィールド・既知の型のみで再構築する（未知キー・未知の型を共有経路へ通さない）。"""
    if not isinstance(packet, dict):
        return None
    out = {}
    for k in _EVIDENCE_PACKET_STR_FIELDS:
        if isinstance(packet.get(k), str):
            out[k] = packet[k]
    for k in _EVIDENCE_PACKET_INT_FIELDS:
        v = packet.get(k)
        if isinstance(v, int) and not isinstance(v, bool):
            out[k] = v
    for k in ("claims", "remaining_gaps", "conflicts"):
        v = packet.get(k)
        if isinstance(v, list):
            out[k] = [x for x in v if isinstance(x, str)]
    ev = packet.get("evidence")
    if isinstance(ev, list):
        out["evidence"] = [_safe_evidence_item(e) for e in ev if isinstance(e, dict)]
    return out
