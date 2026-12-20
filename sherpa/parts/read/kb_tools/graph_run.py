"""グラフの道具（graph_resolve・graph_impact・graph_neighbors）。"""
from __future__ import annotations

import time

from .... import graph_coverage, graph_impact_view, path_rules
from ....ingest import neo4j_deadline, world_neo4j_sources
from . import base, doc_paths, graph_cards

HEAD_STOPPED = graph_impact_view.HEAD_STOPPED

# 言及の辺の種類（資料が名前に触れている位置。構造の辺とは別の欄で返す）
_MENTION_EDGE = "DOCUMENTS"
# 影響先のファイルの先頭を読む大きさ（バイト・行と大きさは `graph_impact_view` で切る）
_HEAD_READ_BYTES = 1024


def _head_reader(world: str, sp, layer, deadline: float | None = None):
    """影響先のファイルの先頭を `file_head` と同じ確かめ（範囲・層・秘匿名・リンク・開いた実体の突き合わせ・伏せ字）と管理者の除外を通して読む関数。
    読めなければ None、期限を過ぎていれば `HEAD_STOPPED`。守ること: 読めない名前の一覧づくり（`missing_doc`）は走らせない。"""
    from ....original_read import head
    rules = path_rules.rules_for(world)

    def head_of(path):
        if deadline is not None and time.monotonic() >= deadline:
            return HEAD_STOPPED
        if not isinstance(path, str) or not path or rules.excluded(path):
            return None
        resolved = doc_paths._safe_original_path(world, path, sp, kinds=doc_paths._FILE_HEAD_KINDS, layer=layer)
        if resolved is None:
            return None
        root, rel, _rp, st = resolved
        f, err = doc_paths._open_verified_original(root, rel, st)
        if err is not None:
            return None
        result = head.file_head(f, clean=base._redact, max_bytes=_HEAD_READ_BYTES)
        return result.get("text") if isinstance(result, dict) and not result.get("error") else None
    return head_of


def _run_graph_query(name: str, args: dict, world: str, sp, layer, tr_max_bytes: int,
                     deadline: float | None = None) -> tuple[dict, set, list, list]:
    """`graph_resolve`・`graph_impact` を実行し、`run_tool` と同じ 4 つ組を返す。
    `deadline` を過ぎていれば・問い合わせの途中で過ぎれば `GrepDeadlineExceeded`（Neo4j の 1 回の待ちは残りの時間までに縮める）。"""
    docs: set = set()
    cites: list = []
    cards: list = []
    # 起点の候補（graph_resolve）→ 識別子からの影響のたどり（graph_impact）。構造の辺だけをたどり、層 code でも使える（資料は返さない）。層 docs は拒否する
    from .... import graph_tools  # 遅延 import（循環回避）
    from ....ingest.world_neo4j import GraphSchemaEraError  # 遅延 import（循環回避）
    if layer == "docs":
        return ({"error": graph_tools.LAYER_REJECT_MESSAGE}, docs, cites, cards)
    sp_g, prefix_error = base._narrow_scope_by_prefix(sp, args.get("path_prefix"))   # 絞り込みは利用者の範囲の内側だけ（広げない）
    if prefix_error:
        return ({"error": graph_tools.INVALID_ARGS_ERROR, "message": prefix_error}, docs, cites, cards)
    base._raise_if_past(deadline)
    try:
        with neo4j_deadline.query_deadline(deadline):
            result = graph_tools.run(name, args, world, sp_g, layer=layer, max_bytes=tr_max_bytes,
                                     head_of=_head_reader(world, sp_g, layer, deadline) if name == "graph_impact" else None)
    except GraphSchemaEraError as e:
        return ({"error": base.GRAPH_REINGEST_ERROR_CODE, "world": e.world, "stored_era": e.stored_era},
                docs, cites, cards)
    fitted = graph_tools.fit_to_bytes(result, tr_max_bytes)
    if fitted is not None:
        result = fitted[0]
    elif graph_tools.json_bytes(result) > tr_max_bytes:
        result = {"error": "tool_result_budget_too_small"}
    return (result, docs, cites, cards)


def _neighbor_view(c: dict, world: str, sp) -> dict:
    """近傍のカード 1 件を AI へ返す形にする。構造の辺は `edges`、資料の中で名前に触れている位置（言及の辺）は `mentions` に分ける。"""
    edges = graph_cards._card_edges_view(c, world, sp)
    view = {"name": c["name"], "role": c.get("role", ""), "category": c.get("category", ""),
            "path": c.get("path", []), "distance": c.get("distance"),
            "edges": [e for e in edges if e.get("type") != _MENTION_EDGE]}
    mentions = [e for e in edges if e.get("type") == _MENTION_EDGE]
    if mentions:
        view["mentions"] = mentions
    return view


def _neighbor_cards_page(page_cards: list, world: str, sp, tr_max_bytes: int, docs: set) -> tuple[list, list, int]:
    """カードを予算で切り詰め、裏付け資料を確かめたカードだけを残す。確かめた doc_id は `docs` に足す。`(切り詰めたカード, 残したカード, 除いたカードの数)` を返す。"""
    clipped = graph_cards._clip_cards(page_cards, max_bytes=tr_max_bytes,
                                      size_of=lambda c: _neighbor_view(c, world, sp), keep_first=True)  # AI へ返す形で測る（巨大な 1 件は最終のクリップに任せる）
    # カード単位で裏付け doc の実在（資料フォルダ・範囲内）を検証し、裏付け doc を主張したのに 1 件も実在しないカードは cards と LLM への view の両方から除外する。doc を主張しないカード（グラフ位相情報等）はそのまま通す
    cards = []
    unverified_cards = 0  # 裏付け資料を確認できず一覧から除いたカードの数
    for c in clipped:
        claimed_ids = graph_cards._card_claimed_doc_ids(c)
        if not claimed_ids:
            cards.append(c)
            continue
        verified_ids = graph_cards._card_verified_doc_ids(c, world, sp)
        if not verified_ids:
            unverified_cards += 1
            continue
        docs |= verified_ids  # 出典付与は検証済み doc のみ（決定的 troubleshoot と同じく edge doc も含める）
        # 検証済み doc_id をカード自身へ同梱する（呼び出し元が Evidence digest を組むときに再検証しない）
        c = {**c, "_verified_doc_ids": sorted(verified_ids)}
        cards.append(c)
    return clipped, cards, unverified_cards


def _neighbors_result(raw_cards, view: list, clipped: list, page_cards: list, offset: int,
                      unverified_cards: int, graph_error_code) -> dict:
    """graph_neighbors の結果（近傍・続きの位置・打ち切りの申告・障害のコード）を組む。"""
    result = {"neighbors": view}
    if offset:
        result["offset"] = offset
    too_broad = getattr(raw_cards, "too_broad", None)
    if too_broad:
        # 起点が多すぎて、たどらずに絞り込みを求めた（近傍が空でも「近傍なし」ではない）。内訳は先頭のフォルダ別・種類別の起点の件数
        result["too_broad"] = {**too_broad, "message": graph_cards._TOO_BROAD_MESSAGE}
    if getattr(raw_cards, "deadline_exceeded", False):
        result["deadline_exceeded"] = True
        result["notice"] = base.DEADLINE_PARTIAL_NOTICE
    for k in ("view", "superseded_starts", "view_note"):   # 見え方・外した置き換わった版の起点の数・見分けられなかったときの注記
        if getattr(raw_cards, k, None):
            result[k] = getattr(raw_cards, k)
    unverified_edges = sum(1 for v in view for e in (*v["edges"], *v.get("mentions", ())) if e.get("unverified"))
    if unverified_cards or unverified_edges:
        # 裏付け資料を確認できなかったカード（一覧から除外）・辺（資料名を伏せて `unverified`）の数。名前は出さない
        result["unverified"] = {k: n for k, n in (("cards", unverified_cards), ("edges", unverified_edges)) if n}
    dataitems_excluded = int(getattr(raw_cards, "dataitems_excluded", 0) or 0)
    if dataitems_excluded:
        result["excluded"] = {"data_items": dataitems_excluded}  # 粒度が細かすぎるため一覧に含めない DataItem（影響の調査で見る）
    # 打ち切りの申告（`coverage`）: 取得時の時間切れ・行数の天井・文書探索の打ち切り（`raw_cards.coverage`）に、カード数の上限を足す。
    # 空・部分結果を「近傍なし」「近傍の全部」と区別させる（`complete:false` のとき `limits[].kind` が理由）。
    coverage = getattr(raw_cards, "coverage", None)
    coverage = coverage.copy() if coverage is not None else graph_coverage.Coverage()
    omitted = None
    if len(clipped) < len(page_cards):
        # 件数／バイト上限で捨てた分がある＝返した近傍は部分集合。打ち切りの事実と総数を返す（モデルが「すべて」と断定しないように）
        # 続きは `next_offset`（1 件も入らなかったときは進まないので付けない）
        partial = coverage.has(graph_coverage.KIND_TIMEOUT, graph_coverage.KIND_ROW_CAP)
        result["truncated"] = True
        # 取得自体が部分結果（時間切れ・行数の天井）なら総数・省略件数は確定できない
        result["count"] = None if partial else len(raw_cards)
        if clipped and not partial:
            result["next_offset"] = offset + len(clipped)
        coverage.add(graph_coverage.KIND_CARD_CAP, graph_coverage.STAGE_CARDS)
        omitted = None if partial else len(page_cards) - len(clipped)
    elif coverage.has(graph_coverage.KIND_TIMEOUT, graph_coverage.KIND_ROW_CAP):
        result["truncated"] = True  # 時間切れの空・天井の部分結果も「一部しか調べていない」＝続きは取れない（総数は不明）
        if offset:
            result["count"] = None
    elif offset:
        result["count"] = None if graph_error_code else len(raw_cards)  # 続きの最後のページ（全体の件数を添える）
    if graph_error_code == graph_coverage.KIND_GRAPH_UNAVAILABLE:
        coverage.add(graph_coverage.KIND_GRAPH_UNAVAILABLE)
    if graph_error_code in (None, graph_coverage.KIND_GRAPH_UNAVAILABLE):
        # `graph_internal_error` は `error_code` だけ（`kind` に対応する語が無い）。`depth`＝近傍たどりの深さの上限（その先に辺が残るかは判定しない＝truncated null）
        result["coverage"] = coverage.as_dict(omitted=omitted, depth=getattr(raw_cards, "depth", None))
        unresolved = getattr(raw_cards, "unresolved", None)
        if unresolved is not None:
            result["unresolved"] = unresolved             # 起点の名前に一致する未解決の参照（保存が無い旧グラフは available:false）
    if graph_error_code:
        # `neighbor_cards` が捕捉した障害コード（`"graph_unavailable"`／`"graph_internal_error"`）を返す（`run_tool` 境界が `backend_failures["graph"]` へ反映する）
        result["error_code"] = graph_error_code
    return result


def _run_graph_neighbors(args: dict, world: str, sp, layer, deadline: float | None, tr_max_bytes: int,
                         graph_only: bool, partial_on_deadline: bool) -> tuple[dict, set, list, list]:
    """`graph_neighbors`（起点の近傍のカード）を実行し、`run_tool` と同じ 4 つ組を返す。"""
    docs: set = set()
    cites: list = []
    cards: list = []
    if layer not in (None, "both"):
        # 層が限定されている間は `graph_neighbors` 自体を拒否する（グラフ traversal は層フィルタ非適用のため、層外の名前・経路・doc_id が漏れる迂回路になる）
        return ({"error": "指定した探す対象（層）では関係グラフの照会は使えません"}, docs, cites, cards)
    from .... import graph_tools, lens_service  # 遅延 import（循環回避）
    from ....ingest.model import NODE_LABELS
    from ....ingest.world_neo4j import GraphSchemaEraError  # 遅延 import（循環回避）
    term = str(args.get("name") or "")
    kind = str(args.get("kind") or "").strip()
    if kind and kind not in NODE_LABELS:
        return ({"error": graph_tools.INVALID_ARGS_ERROR,
                 "message": f"kind は {', '.join(sorted(NODE_LABELS))} のいずれか"}, docs, cites, cards)
    sp_n, prefix_error = base._narrow_scope_by_prefix(sp, args.get("path_prefix"))   # 絞り込みは利用者の範囲の内側だけ（広げない）
    if prefix_error:
        return ({"error": graph_tools.INVALID_ARGS_ERROR, "message": prefix_error}, docs, cites, cards)
    sp = sp_n   # 以降の裏付け資料の検証も、狭めた範囲で行う
    kind_kw = {"kind": kind} if kind else {}
    try:
        if not term:
            raw_cards = []
        elif world_neo4j_sources.graph_withheld(world, sp):
            raw_cards = lens_service.NeighborCardsFailure(graph_coverage.KIND_GRAPH_UNAVAILABLE)
        elif graph_only:
            raw_cards = lens_service.neighbor_cards_graph_only(world, term, sp, **kind_kw)
        else:
            raw_cards = lens_service.neighbor_cards(
                world, term, sp, **kind_kw,
                **({"deadline": deadline, "partial_on_deadline": partial_on_deadline} if deadline is not None else {}))
    except GraphSchemaEraError as e:
        # 世代不一致は調査を終端させず、MCP 側と同じ機械可読コードのツール結果へ変換して返す（`_record_tool_result_error_code` が `graph_schema_era_mismatch` を立てる）
        return ({"error": base.GRAPH_REINGEST_ERROR_CODE, "world": e.world, "stored_era": e.stored_era},
                docs, cites, cards)
    # `neighbor_cards` が内部で捕捉した障害のコード（`NeighborCardsFailure.error_code`・無ければ None）
    _graph_error_code = getattr(raw_cards, "error_code", None)
    # 4 つ目の戻り値（カードのサイドカー）は件数＋直列化バイト上限でクリップする（超過分は捨てる・fail-closed）。Neo4j 側の取得件数上限（`lens_service`）は触らない
    try:
        offset = max(0, int(args.get("offset") or 0))
    except (TypeError, ValueError):
        offset = 0
    page_cards = list(raw_cards)[offset:]  # 並びは `lens_service._card_order` で固定（取得のたびに同じ並び）
    clipped, cards, unverified_cards = _neighbor_cards_page(page_cards, world, sp, tr_max_bytes, docs)
    view = [_neighbor_view(c, world, sp) for c in cards]
    result = _neighbors_result(raw_cards, view, clipped, page_cards, offset, unverified_cards, _graph_error_code)
    return (result, docs, cites, cards)
