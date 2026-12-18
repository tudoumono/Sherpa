"""影響のたどり・近傍の辺の見え方（最新の時点／期の時点）の決め方と、Cypher の述語。

設計: docs/proposals/2026-12-17-差分保存の重ね合わせ方式.md「7.4 読む側」
"""
from __future__ import annotations

import logging

_log = logging.getLogger("sherpa")

# 辺の見え方の述語（`$view` が None なら絞らない・`views` の無い辺はどちらの見え方でも通す）
VIEW_PRED = "($view IS NULL OR e.views IS NULL OR $view IN e.views)"

_MARKED: dict = {}   # (資料フォルダ, 保存世代) -> 期の印（`latest`）を持つノードがあるか

# 期の印の有無を確かめられず、見え方で絞らずにたどったときの注記（道具・画面の結果の `view_note`）
VIEW_UNKNOWN_NOTE = "期の見分けができなかったので、全部の期の辺をたどった（置き換わった版の関係が混ざることがある）"
DELETED_START_NOTE = "起点は最新の時点で削除された版（変更一覧の削除の行）。その期の時点の関係をたどった（最新の時点では使われていない）"
DELETED_SOME_NOTE = "起点の一部は最新の時点で削除された版（変更一覧の削除の行）。ほかの起点も最新の時点では使われていない版。その期の時点の関係をたどった"


# 保存世代の値（読み取りの問い合わせの RETURN に足して、`world_marked` に渡す）
GENERATION_EXPR = "coalesce(gm.active_generation, gm.generation)"


def world_marked(session, world_id: str, generation) -> bool | None:
    """資料フォルダの保存世代 `generation` のグラフに、期の印 `latest` を持つノードが 1 つでもあるか。資料フォルダと保存世代ごとに 1 回だけ問う。
    世代が分からない（None）ときは False。問い合わせが安全弁で打ち切られたときは None（確かめられなかった・覚えない）。"""
    from .world_neo4j import GraphQueryOverloadError, _generation_pred, _run_read_capped
    if generation is None:
        return False
    key = (world_id, generation)
    if key not in _MARKED:
        try:
            hit = _run_read_capped(
                session, "OPTIONAL MATCH (gm:SherpaMeta {world_id:$w}) WITH gm "
                f"MATCH (n:Entity {{world_id:$w}}) WHERE n.latest IS NOT NULL AND {_generation_pred('n')} RETURN 1 AS x LIMIT 1",
                world=world_id, w=world_id)
        except GraphQueryOverloadError as e:
            _log.warning("world_neo4j_view: 期の印の有無を確かめられませんでした world=%s reason=%s", world_id, e.reason)
            return None
        _MARKED[key] = bool(hit)
    return _MARKED[key]


def visible_basis(world_id: str, path: str | None, basis, scope_prefixes=None):
    """読み手に返す `latest_basis`。`deleted` は、削除の行を書いた変更一覧のどれかが読み手の範囲の中で、除外・秘匿でないときだけ返す
    （そうでなければ None＝最新の時点で使わないという状態だけにし、削除の根拠は出さない）。"""
    if basis != "deleted":
        return basis
    from .. import path_rules, period_compare
    from .. import scope as scope_mod
    from .text_kind import is_sensitive_doc_id
    rules = path_rules.rules_for(world_id)

    def readable(src: str) -> bool:
        return ((scope_prefixes is None or scope_mod.in_scope(src, scope_prefixes))
                and not rules.excluded(src) and not is_sensitive_doc_id(src))
    return basis if path and any(readable(src) for src in period_compare.deletion_sources(world_id, path)) else None


def deleted_flag(world_id: str, r: dict, scope_prefixes) -> dict:
    """削除の版の候補の印。根拠の変更一覧を読み手が読めれば `deleted`、読めなければ最新の時点で使わないという状態だけ（`not_latest`）。"""
    if r.get("latest_basis") != "deleted":
        return {}
    shown = visible_basis(world_id, r.get("path"), "deleted", scope_prefixes)
    return {"deleted": True} if shown == "deleted" else {"not_latest": True}


def impact_view(latests, marked=lambda: False) -> str | None:
    """起点の印 `latest` の並びから、たどる辺の見え方。全部 false なら `period`、印のある起点があれば `latest`。
    印が 1 つも無いときは、資料フォルダが期の印を持てば（`marked()`）`latest`、持たなければ None（見え方で絞らない）。"""
    latests = list(latests)
    if all(x is None for x in latests):
        return "latest" if latests and marked() else None
    return "period" if all(x is False for x in latests) else "latest"


def pick_view(starts: dict, info: dict | None, marked=lambda: False) -> str | None:
    """起点 `cid → {latest, …}` の見え方を返す。`latest` なら置き換わった版の起点を `starts` から外す。
    `info` があれば見え方を `view` に、外した数を `superseded_starts` に、外した起点を `superseded_cids` に入れる（見え方で絞らないときは入れない）。
    期の印の有無を確かめられなかった（`marked()` が None）ときは絞らず、`info["view_note"]` に `VIEW_UNKNOWN_NOTE` を入れる。"""
    latests = [s.get("latest") for s in starts.values()]
    known = marked() if latests and all(x is None for x in latests) else False
    if info is not None and known is None:
        info["view_note"] = VIEW_UNKNOWN_NOTE
    view = impact_view(latests, lambda: known is True)
    if view == "latest":
        gone = [c for c, s in starts.items() if s.get("latest") is False]
        for c in gone:
            del starts[c]
        if info is not None and gone:
            info["superseded_starts"], info["superseded_cids"] = len(gone), sorted(gone)
    gone = [s for s in starts.values() if s.get("latest_basis") == "deleted"]
    if info is not None and view == "period" and gone:
        info["view_note"] = DELETED_START_NOTE if len(gone) == len(starts) else DELETED_SOME_NOTE
    if info is not None and view is not None:
        info["view"] = view
    return view
