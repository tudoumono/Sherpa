"""回答と調査の記録で共用する出典。取得の記録と引用は資料の単位で照らし合わせる。"""
from __future__ import annotations

import re

from . import retrieval_ledger as ledger


def _rows(value):
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def _index(value, key="path"):
    return {x[key]: x for x in _rows(value) if isinstance(x.get(key), str) and x[key].strip()}


def _positions(doc, ref, citation):
    positions = []
    for loc in doc["loc"] if isinstance(doc.get("loc"), list) else []:
        if isinstance(loc, str) and loc:
            page = re.fullmatch(r"p\.(\d+)", loc)
            positions.append(f"{page[1]} ページ" if page else "見出し" if loc == "outline" else loc)
    if isinstance(citation.get("locator_hint"), str) and citation["locator_hint"]:
        positions.append(str(citation["locator_hint"]))
    ranges = doc.get("read") or ref.get("ranges") or [citation.get("span")]
    for pair in ranges if isinstance(ranges, list) else []:
        if isinstance(pair, list) and len(pair) == 2 and all(type(n) is int for n in pair) and 0 < pair[0] <= pair[1]:
            positions.append(f"行{pair[0]}" if pair[0] == pair[1] else f"行{pair[0]}-{pair[1]}")
    more = doc.get("read_more") or ref.get("ranges_more")
    if type(more) is int and more > 0:
        positions.append(f"ほか {more} か所")
    return list(dict.fromkeys(positions))


def _classify(doc, cited, found, failed, read, complete):
    snippet = doc.get("content_kind") == "snippet"
    content = doc.get("tier") in (ledger.TIER_ADOPTED, ledger.TIER_RETRIEVED)
    if cited and (content or read):
        return "回答の根拠", "検索結果に本文の一部" if snippet else ""
    if read or (content and not snippet and doc.get("content_kind") == "read"):
        return "その他の参考資料", ""
    if failed or doc.get("failed"):
        return "読み取れなかった資料", failed or "読み取りに失敗しました"
    if doc.get("image"):
        return "その他の参考資料", "ページの画像を取得しました。AIへの画像入力は未確認です"
    if not complete and (found or snippet or doc.get("tier") == ledger.TIER_FOUND):
        return "記録不足", ("検索で本文の一部" if snippet else "検索でファイル名") + "を取得。追加の読み取りは未確認です"
    if snippet or found or doc.get("tier") == ledger.TIER_FOUND:
        reason = "検索結果に本文の一部" if snippet or content else "ファイル名" if doc else "検索結果"
        return "検索で見つかっただけ", reason + ("（取得記録に欠けがあります）" if not complete else "")
    if content:
        return "記録不足", "内容の取得記録があります。検索と読み取りの区別はできません"
    return "記録不足", "資料の取得状況を確認できません"


def source_rows(answer: dict) -> list[dict]:
    """公開済みの資料と、回答時に範囲・実在を確認した追加分に限って分類する。内部の印や取得記録は返さない。"""
    cit = answer.get("citations") if isinstance(answer.get("citations"), dict) else {}
    data = answer.get("data") if isinstance(answer.get("data"), dict) else {}
    docs = _index(cit.get("docs"), "doc")
    for path, result in _index(cit.get("read_results"), "doc").items():
        doc = docs.get(path, {})
        docs[path] = {**doc, **result, "loc": (doc.get("loc") or []) + (result.get("loc") or [])}
    refs = _index(answer.get("referenced_docs"))
    sources = _index(answer.get("sources"), "doc_id")
    extra = _index(cit.get("extra_sources"), "doc_id")
    found = _index(answer.get("found_docs"))
    failures = _index(answer.get("sources_unverified"))
    citations = {}
    for c in _rows(data.get("citations")):
        if isinstance(c.get("doc_id"), str) and c["doc_id"].strip():
            citations.setdefault(c["doc_id"], []).append(c)
    cited = {m["doc"] for m in _rows(cit.get("marks")) if isinstance(m.get("doc"), str)
             and m.get("state") == "doc_read" and (m.get("source") in ("block", "claim") or m.get("loc"))}
    out = []
    visible = sources | refs | extra | found | failures | citations
    for path in visible:
        doc, ref = docs.get(path, {}), refs.get(path, {})
        quotes = citations.get(path, [])
        positions = _positions(doc, ref, {})
        for quote in quotes:
            positions.extend(_positions({}, {}, quote))
        positions = list(dict.fromkeys(positions))
        read = bool(ref.get("ranges") and positions) or (not cit and any(q.get("quote") for q in quotes))
        failure = failures.get(path, {}).get("reason") or ("原因不明" if path in failures else "")
        group, reason = _classify(doc, path in cited or bool(quotes and not cit), path in found, failure, read,
                                  cit.get("record_complete") is True)
        out.append({"path": path, "group": group, "positions": positions, "reason": reason})
    for path, result in _index(cit.get("read_results"), "doc").items():
        if result.get("failed") and path not in visible:
            out.append({"anonymous": True, "path": "資料を特定できません", "group": "読み取れなかった資料",
                        "positions": [], "reason": "読み取り失敗。原本または表示権限を確認できないため名前を省略しました"})
    return out
