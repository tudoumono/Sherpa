"""`test_codex_workspace_authoring.py` のうち、1 秒以上かかるテスト。"""
from __future__ import annotations


import pytest

from test_codex_workspace_authoring import (  # noqa: F401
    _PY,
    _facts_snippet,
    _msg,
    _run_fake,
    _unit_compat_env,
    _codex_cli_present,
)

pytestmark = pytest.mark.slow


@pytest.mark.parametrize("entries,field,expected", [
    ([("tool_result_clipped", 2), ("total_budget_hit", 1)], "tool_result_clipped", 2),
    ([("search_truncated", 3)], "search_truncated", 3),
    ([("tool_calls_exhausted", 2)], "tool_calls_exhausted", None),     # 書く所の無い種類は取り込まない
])
@pytest.mark.parametrize("fallback", [False, True])
def test_limit_facts_absorbed_into_env_limits(tmp_path, monkeypatch, fallback, entries, field, expected):
    """mcp_server が記録の事実に書いた打ち切りの種類を env["limits"] へ合流させる（件数は累算）。
    非サンドボックス経路（記録の置き場が `.tmp/` の中）でも同じ。書く所の無い種類（total_budget_hit・tool_calls_exhausted）は取り込まない。"""
    rows = [{"tool": "read_doc", "facts": {"limits": [f]}} for f, n in entries for _ in range(n)]
    body = _PY + _facts_snippet(rows) + _msg("消費税率は10%です。")
    _, env = _run_fake(tmp_path, monkeypatch, body, f"facts-limits-{fallback}-{field}-u1", sandbox="0" if fallback else None)
    assert (env.get("limits") or {}).get(field) == expected
    if field == "tool_result_clipped":
        assert "total_budget_hit" not in env["limits"]
