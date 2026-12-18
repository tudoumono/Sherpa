"""利用統計の打ち切り（limits）の語彙と、経路ごとの欄の対応・キャッシュ書き込みの欄の小部品。"""
from __future__ import annotations


# SQL集計後、経路別定義で計測項目と未計測項目を分けて返す。イベントが一度も書かれない項目も、計測対象なら集計値0を保つ。
_API_USAGE_LIMIT_FIELDS = {
    "tool_result_clipped": "count",
    "total_budget_hit": "flag",
    "context_compactions": "count",
    "synthesis_truncated": "flag",
    "depth_escalated": "flag",
    "search_truncated": "count",
    "auto_continues": "count",
    "backend_unavailable_fulltext": "flag",
    "backend_unavailable_graph": "flag",
    "graph_reingest_required": "flag",
}
_USAGE_LIMIT_FIELDS_BY_ROUTE = {
    "codex": {
        "tool_result_clipped": "count",
        "total_budget_hit": "flag",
        "search_truncated": "count",
        "auto_continues": "count",
        "repeated_tool_call": "count",
        "tool_calls_exhausted": "flag",
        "backend_unavailable_fulltext": "flag",
        "backend_unavailable_graph": "flag",
        "graph_reingest_required": "flag",
    },
    # API 集計対象の provider 名。未知の provider は計測対象にしない。
    "openai": _API_USAGE_LIMIT_FIELDS,
    "ollama": _API_USAGE_LIMIT_FIELDS,
    "gemini": _API_USAGE_LIMIT_FIELDS,
    "bedrock": _API_USAGE_LIMIT_FIELDS,
}
_USAGE_LIMIT_INT_FIELDS = tuple(dict.fromkeys(
    field for route_fields in _USAGE_LIMIT_FIELDS_BY_ROUTE.values()
    for field, kind in route_fields.items() if kind == "count"))
_USAGE_LIMIT_BOOL_FIELDS = tuple(dict.fromkeys(
    field for route_fields in _USAGE_LIMIT_FIELDS_BY_ROUTE.values()
    for field, kind in route_fields.items() if kind == "flag"))
_USAGE_LIMIT_FIELD_KINDS = _USAGE_LIMIT_FIELDS_BY_ROUTE["codex"] | _API_USAGE_LIMIT_FIELDS


def _usage_limits_provider_row(row: dict) -> dict:
    """provider別に計測対象だけを値として返し、未計測項目は null にする。"""
    measured = _USAGE_LIMIT_FIELDS_BY_ROUTE.get(row["provider"])
    result = {"provider": row["provider"], "turns": row["turns"] or 0}
    for field, kind in _USAGE_LIMIT_FIELD_KINDS.items():
        value = row[f"{field}_turns"] or 0
        result[f"{field}_turns"] = value if measured is not None and field in measured else None
        if kind == "count":
            total = row[f"{field}_total"]
            result[f"{field}_total"] = (
                int(total or 0) if measured is not None and field in measured else None)
    return result


# 物理削除した会話の回答の利用量の合計を持つ `usage_events.kind`。トークンの集計ではチャットに足し、補助の AI の集計からは除く。
_DELETED_CHAT_KIND = "chat-deleted"


# キャッシュ書き込み量の集計は、報告のあった行だけの合計（`cache_write`・全行が不明なら None）と、不明だった行（ターン／呼び出し）の数（`cache_write_unknown`）を並べて返す。0 に丸めず、不明が混ざる集計は `cache_write_unknown > 0` で分かる。
def _cache_write_fields(r) -> dict:
    return {"cache_write": int(r["cache_write"]) if r["cache_write"] is not None else None,
            "cache_write_unknown": int(r["cache_write_unknown"] or 0)}
