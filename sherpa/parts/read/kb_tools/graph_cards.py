"""グラフの近傍カードの切り詰めと、カードの出典の検証。"""
from __future__ import annotations

from ....ingest import text_kind
from . import base, doc_paths


# graph_neighbors のカード件数上限（troubleshoot UI 用サイドカー・env 化しない）
_GRAPH_CARDS_MAX = 30
# graph_neighbors の起点が上限を超えたとき（たどらずに返す）の案内
_TOO_BROAD_MESSAGE = ("起点の候補が多すぎるため、関係をたどっていません。path_prefix（フォルダ）か kind（種類）で絞って聞き直してください"
                      "（by_folder・by_kind が当てはまる起点の件数）。")

def _clip_cards(cards: list, max_count: int = _GRAPH_CARDS_MAX, max_bytes: int = base.TOOL_RESULT_MAX_BYTES,
                size_of=None, keep_first: bool = False) -> list:
    """`cards`（`graph_neighbors` のカード・troubleshoot UI 用サイドカー）を件数＋直列化バイト上限で切り詰める（超過分は捨てる・fail-closed）。
    各カードを仮に追加した候補リスト全体の実直列化バイト数が `max_bytes` を超えるなら、そのカードを追加せず打ち切る（巨大な単一カードも弾く）。
    `size_of` があれば、各カードをその形（AI へ返す形）にして測る。`keep_first` なら先頭の 1 件は予算を超えても入れる（続きが進むように）。
    """
    out: list = []
    views: list = []
    for c in cards[:max_count]:
        candidate = out + [c]
        if size_of:
            views.append(size_of(c))
        if base._result_byte_size(views if size_of else candidate) > max_bytes:
            if keep_first and not out:
                out = candidate
            break
        out = candidate
    return out

def _card_source_ok(doc, world: str, sp, cache: dict) -> bool:
    """辺の根拠が指す資料が、実在・範囲内・非秘匿か（辺の `doc` と同じ検証。同じ資料は 1 度だけ調べる）。"""
    if not doc or text_kind.is_sensitive_doc_id(str(doc)):
        return False
    if doc not in cache:
        cache[doc] = doc_paths.verify_doc_exists(doc, world, sp)
    return cache[doc]


def _card_sources_view(sources: list, world: str, sp, cache: dict, limit: int = 3) -> tuple:
    """辺の根拠（`sources`）を LLM 向けに写す。資料（`doc_id`・`file`・`from_def.file`）が検証を通らない根拠は除く（伏せた件数は数えない）。"""
    from .... import graph_tools  # 遅延 import（循環回避）
    views = (graph_tools.source_view(s, lambda d: _card_source_ok(d, world, sp, cache)) for s in sources or [])
    out = [v for v in views if v is not None]
    # 検証で除いた後に先頭 `limit` 件へ切る（先に切ると有効な根拠が検証で落ちた根拠に押し出される）。切った分は戻り値の 2 つ目
    return out[:limit], max(0, len(out) - limit)


def _card_edges_view(card: dict, world: str | None = None, sp=None) -> list:
    """1 件の `graph_neighbors` card が持つ代表経路の辺（`evidence.edges`）を、LLM 向け `view` 用に既知キーだけ写して返す。`doc` は検証済み集合にある KB 内 rel_path だけ出す。壊れた・古い形の辺があっても落とさず、あるキーだけ拾う。"""
    ev = card.get("evidence", {}) or {}
    verified = card.get("_verified_doc_ids")
    out = []
    cache: dict = {}
    for e in ev.get("edges", []) or []:
        if not isinstance(e, dict):
            continue
        item = {k: e[k] for k in ("type", "from", "to", "doc", "via", "rule") if e.get(k)}
        if "line" in e and e["line"] is not None:
            item["line"] = e["line"]
        if world is not None and e.get("sources"):
            item["sources"], cut = _card_sources_view(e["sources"], world, sp, cache)
            item["sources_overflow_count"] = int(e.get("sources_overflow_count") or 0) + cut
        # 検証済み集合に無い doc を持つ辺は、doc を落として `unverified` を立てる（辺ごと消すと経路が繋がって見えて確定根拠に化ける。実在しない原本は名指しさせない）
        if item.get("doc") and verified is not None and item["doc"] not in set(verified):
            item.pop("doc", None)
            item["unverified"] = True
        if item:
            out.append(item)
    return out

def _card_claimed_doc_ids(card: dict) -> set:
    """1 件の `graph_neighbors` card（troubleshoot 原因候補）が根拠として主張する（未検証の）doc（`evidence.grep[].doc_id`／`evidence.edges[].doc`）の集合を返す。"""
    ev = card.get("evidence", {}) or {}
    doc_ids = {g.get("doc_id") for g in ev.get("grep", []) if g.get("doc_id")}
    doc_ids |= {e.get("doc") for e in ev.get("edges", []) if e.get("doc")}
    return doc_ids

def _card_verified_doc_ids(card: dict, world: str, scope_paths=None) -> set:
    """1 件の card が主張する doc のうち、資料フォルダ内に実在するものの集合を返す（カード単位の検証）。
    グラフは取り込み時点のスナップショットなので、原本が後から消えても card は残りうる。裏付け doc を主張したのに 1 件も実在しない card は無効（呼び出し元の `run_tool` が除外する）。doc を主張しない card は検証の対象外。
    """
    doc_ids = _card_claimed_doc_ids(card)
    return {d for d in doc_ids if doc_paths.verify_doc_exists(d, world, scope_paths)}
