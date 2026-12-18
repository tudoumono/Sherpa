"""検索の道具が控えるヒットの点数と順位。"""
from __future__ import annotations

from .... import mcp_context


def _set_hit_scores(scores: list) -> None:
    """直前の `es_search` が返したヒットの点数（結果の `hits` と同じ並び）を、いまの道具の文脈へ控える。"""
    mcp_context.current().hit_scores = list(scores)


def _set_hit_ranks(ranks: list) -> None:
    """直前の検索が返したヒットの元の順位（秘匿の除外・資料ごとの束ねの前の並びでの順位・結果の `hits` と同じ並び）を、いまの道具の文脈へ控える。"""
    mcp_context.current().hit_ranks = list(ranks)


def pop_hit_ranks() -> list:
    """`_set_hit_ranks` で控えた順位を取り出して空にする（道具の呼び出しの記録が、結果を変えずに順位を読むため）。"""
    ctx = mcp_context.current()
    out, ctx.hit_ranks = ctx.hit_ranks, []
    return out


def pop_hit_scores() -> list:
    """`_set_hit_scores` で控えた点数を取り出して空にする（道具の呼び出しの記録が、結果を変えずに点数を読むため）。"""
    ctx = mcp_context.current()
    out, ctx.hit_scores = ctx.hit_scores, []
    return out
