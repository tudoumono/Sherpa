"""受領共有の読み取りと、通常共有・写しに共通する内部情報の除去。"""
from __future__ import annotations

from ... import answer_shape
from ...ingest import importance
from ..conversations import _resolve_received_share_msg_src
from ..db import _connect, _ensure
from ..feedback import get_feedback_by_message_ids_for_user
from . import evidence


def _filter_importance_from_citations(cites):
    """citation 形（`{doc_id, ...}`）のリストから、重要度設定ファイル自体を指す要素を除外する（`sources[]` と `data.citations[]` が共用）。リストでなければそのまま返す。"""
    if not isinstance(cites, list):
        return cites
    return [c for c in cites
           if not (isinstance(c, dict) and importance.is_importance_control_path(c.get("doc_id") or ""))]


def _filter_importance_from_edges(edges):
    """graph edge 形（`{doc, ...}`）のリストから、重要度設定ファイル自体を来歴に持つ要素を除外する（troubleshoot 候補の `evidence.edges[]` 用）。リストでなければそのまま返す。"""
    if not isinstance(edges, list):
        return edges
    return [e for e in edges
           if not (isinstance(e, dict) and importance.is_importance_control_path(e.get("doc") or ""))]


def _filter_importance_from_candidates(candidates):
    """troubleshoot レンズの候補（`data.candidates[]`）から重要度設定ファイルへの参照を落とす。候補自身が対象なら丸ごと落とし、残った候補の `evidence.grep`/`evidence.edges` も個別に判定する。リストでなければそのまま返す。"""
    if not isinstance(candidates, list):
        return candidates
    out = []
    for cand in candidates:
        if not isinstance(cand, dict):
            out.append(cand)
            continue
        if importance.is_importance_control_path(cand.get("name") or ""):
            continue
        ev = cand.get("evidence")
        if isinstance(ev, dict):
            new_ev = dict(ev)
            if isinstance(ev.get("grep"), list):
                new_ev["grep"] = _filter_importance_from_citations(ev["grep"])
            if isinstance(ev.get("edges"), list):
                new_ev["edges"] = _filter_importance_from_edges(ev["edges"])
            if new_ev != ev:
                cand = {**cand, "evidence": new_ev}
        out.append(cand)
    return out


def _filter_importance_from_impact_items(items):
    """impact レンズの `items[]`/`presumed[]` から、重要度設定ファイルを来歴に持つ evidence だけを落とす（要素自体は残す）。リストでなければそのまま返す。"""
    if not isinstance(items, list):
        return items
    out = []
    for it in items:
        if not isinstance(it, dict) or not isinstance(it.get("evidence"), list):
            out.append(it)
            continue
        filtered_ev = _filter_importance_from_edges(it["evidence"])
        out.append({**it, "evidence": filtered_ev} if filtered_ev != it["evidence"] else it)
    return out


def _intersect_sources_verified(sv, sources):
    """`sources_verified`（精読済み doc_id の集合）を、残った `sources[]` の doc_id 集合と再交差する。`sv` がリストでなければそのまま返す。"""
    if not isinstance(sv, list):
        return sv
    survived_ids = {s.get("doc_id") for s in sources if isinstance(s, dict)} if isinstance(sources, list) else set()
    return sorted(d for d in sv if isinstance(d, str) and d in survived_ids)


def _redact_importance_from_answer_data(data):
    """`answer.data` から重要度設定ファイル由来の citation/evidence 参照と、既知の行の重要度の欄を落とす（`data.citations`・Evidence Packet の `source_path`/`matched_doc_ids`・troubleshoot 候補・impact の items/presumed）。`_safe_share_answer` と `_strip_shared_message` が共用する。`data` が dict でなければそのまま返す。"""
    if not isinstance(data, dict):
        return data
    out = dict(data)
    if isinstance(out.get("citations"), list):
        out["citations"] = _filter_importance_from_citations(out["citations"])
    if isinstance(out.get("evidence_packet"), dict):
        out["evidence_packet"] = evidence._safe_evidence_packet(out["evidence_packet"])
    if isinstance(out.get("candidates"), list):
        out["candidates"] = _filter_importance_from_candidates(out["candidates"])
    if isinstance(out.get("items"), list):
        out["items"] = _filter_importance_from_impact_items(out["items"])
    if isinstance(out.get("presumed"), list):
        out["presumed"] = _filter_importance_from_impact_items(out["presumed"])
    for k in ("citations", "candidates", "items", "presumed"):
        if isinstance(out.get(k), list):
            out[k] = _drop_importance_keys(out[k])
    if isinstance(out.get("claims"), list):
        # 区分（確定/推定/不明）と理由コードを allowlist で再構築する。
        out["claims"] = [x for x in (evidence._safe_claim(c) for c in out["claims"]) if x is not None]
    if isinstance(out.get("reconciliation"), list):
        out["reconciliation"] = [x for x in (evidence._safe_reconciliation_row(r) for r in out["reconciliation"]) if x is not None]
    return out


_IMPORTANCE_KEYS = ("importance", "importance_reason", "importance_source", "importance_mixed")


def _drop_importance_keys(srcs: list) -> list:
    """出典の各行から重要度の欄を外す（過去に保存された回答に欄があっても共有には出さない）。"""
    return [{k: v for k, v in c.items() if k not in _IMPORTANCE_KEYS} if isinstance(c, dict) else c for c in srcs]


def _share_new_shape_fields(answer: dict) -> dict:
    """新しい欄を共有向けにする（`answer_shape.safe_new_fields`）。"""
    out = answer_shape.safe_new_fields(answer)
    if isinstance(out.get("referenced_docs"), list):  # 共有の出典から外れる資料（重要度設定ファイル）は参照した資料の行からも外す
        out["referenced_docs"] = [r for r in out["referenced_docs"] if not importance.is_importance_control_path(r["path"])]
    return out


def _strip_shared_message(m: dict) -> dict:
    """受領共有の read path で内部情報を落とす（route/trace は常に NULL・answer 内の question/route/trace も除去）。
    所有者本人の read には使わない（呼び出し側が origin='received_share' のときだけ適用する）。
    """
    out = {**m, "route": None, "trace": None}
    a = out.get("answer")
    # usage・usage_sub・usage_subs・codex_usage_total・tool_use・call_stats・citations（取得の記録と本文の印）も内部情報として受領共有では伏せる。
    _drop = ("question", "route", "trace", "usage", "usage_sub", "usage_subs", "codex_usage_total",
             "trimmed", "tool_use", "call_stats") + answer_shape.INTERNAL_ANSWER_KEYS
    if isinstance(a, dict):
        needs_copy = any(k in a for k in _drop)
        # 通常の受領共有は元会話の answer をそのまま読むため、`sources[]`・`data.citations[]`・Evidence Packet の `source_path`/`matched_doc_ids` から重要度設定ファイルへの参照をここでも落とす。
        srcs = a.get("sources")
        filtered_sources = _drop_importance_keys(_filter_importance_from_citations(srcs)) if isinstance(srcs, list) else srcs
        if isinstance(srcs, list) and filtered_sources != srcs:
            needs_copy = True
        # フィルタで sources から消えた doc_id を sources_verified からも外す。
        sv = a.get("sources_verified")
        filtered_sv = _intersect_sources_verified(
            sv, filtered_sources if isinstance(srcs, list) else srcs) if isinstance(sv, list) else sv
        if isinstance(sv, list) and filtered_sv != sv:
            needs_copy = True
        data = a.get("data")
        filtered_data = _redact_importance_from_answer_data(data) if isinstance(data, dict) else data
        if isinstance(data, dict) and filtered_data != data:
            needs_copy = True
        new_fields = _share_new_shape_fields(a)
        if any(k in a for k in answer_shape.NEW_SHAPE_KEYS) and any(a.get(k) != new_fields.get(k) for k in answer_shape.NEW_SHAPE_KEYS):
            needs_copy = True
        # 調査の記録は会話の持ち主だけが取れるため、受領共有の読者には「記録あり」の旗を見せない。
        inv = a.get("investigation")
        if isinstance(inv, dict) and "recorded" in inv:
            needs_copy = True
        if needs_copy:
            new_a = {k: v for k, v in a.items() if k not in _drop and k not in answer_shape.NEW_SHAPE_KEYS}
            new_a.update(new_fields)
            if isinstance(inv, dict) and "recorded" in inv:
                new_a["investigation"] = {k: v for k, v in inv.items() if k != "recorded"}
            if isinstance(srcs, list):
                new_a["sources"] = filtered_sources
            if isinstance(sv, list):
                new_a["sources_verified"] = filtered_sv
            if isinstance(data, dict):
                new_a["data"] = filtered_data
            out["answer"] = new_a
    return out


def get_conversation_for_read(uid, cid) -> dict | None:
    """current user が読める会話（所有 or 有効な受領共有）。読めなければ None、無効共有は share_status を付す。
    受領共有はメッセージを `source_conversation_id` から返すが、`conversation.id` は wrapper（cid）を維持する。
    """
    _ensure()
    with _connect() as c:
        conv = c.execute(
            "SELECT id, user_id, version, title, codex_session_id, origin, source_conversation_id, "
            "share_id, shared_by_user_id, read_only, contains_personal_workspace, "
            "forked_from_share_id, forked_from_user_id, forked_at, created_at, updated_at "
            "FROM conversations WHERE id=%s AND deleted_at IS NULL AND origin<>'publication'", (cid,)).fetchone()
        if not conv or conv["user_id"] != uid:
            return None
        msg_src = conv["id"]
        if conv["origin"] == "received_share":
            # 本文は元会話から都度読む（`search_conversations` と同じ判定を共用）。
            msg_src, status = _resolve_received_share_msg_src(
                c, uid, conv["share_id"], conv["source_conversation_id"])
            if status is not None:
                return {"conversation": conv, "messages": [], "share_status": status}
        # 守ること: 受領共有は個人の行を本文と同じ 1 つの文で除く。
        personal_cond = " AND personal IS NOT TRUE" if conv["origin"] == "received_share" else ""
        msgs = c.execute(
            "SELECT id, role, content, lens, route, trace, answer, created_at FROM messages "
            f"WHERE conversation_id=%s{personal_cond} ORDER BY id", (msg_src,)).fetchall()
    # フィードバック取得は自前で別の `_connect()` を取るため、with ブロックを抜けて 1 本目の接続を返却してから呼ぶ。
    # 読者（uid）自身のフィードバックだけを assistant メッセージに同梱する（受領共有の閲覧者には所有者の分が出ない）。
    fb_map = get_feedback_by_message_ids_for_user(
        [m["id"] for m in msgs if m["role"] == "assistant"], uid)
    # `route`/`trace` と同様、キーは常に存在し無ければ null。
    msgs = [{**m, "feedback": fb_map.get(m["id"])} for m in msgs]
    if conv["origin"] == "received_share":
        # 受領共有は答え/出典だけ見せる。route/trace と確認カード（answer.question）は内部情報を含むため常に落とす。
        msgs = [_strip_shared_message(m) for m in msgs]
    msgs = [answer_shape.drop_internal_answer(m) for m in msgs]
    return {"conversation": conv, "messages": msgs}
