"""管理者の利用明細で、文脈あふれのターンが「文脈の長さを超えた」と分かること。"""
from __future__ import annotations

from sherpa import usage_export as UE


def _cell(answer: dict, header: str):
    return UE._turns_row({"conversation_id": 1, "message_id": 2}, answer)[UE._TURNS_HEADER.index(header)]


def test_a_context_overflow_turn_is_marked_as_exceeding_the_context_length():
    overflow = {"codex_error_code": "context_window_exceeded", "limits": {"total_budget_hit": True}}
    assert _cell(overflow, "文脈の長さを超えた") is True
    assert _cell({"codex_error_code": "usage_limit_exceeded"}, "文脈の長さを超えた") is False
    assert UE._LIMIT_LABELS["total_budget_hit"] != "累計の読取量に到達"   # 文脈の長さの超過も数える列だと見出しで分かる
