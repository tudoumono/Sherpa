"""見出しの一覧（doc_outline）と資料の比較（compare_documents）が、上限に届いても読める形で返ること。
内側の切り詰めが最終形の JSON で上限に収め、外側の再切り詰め（`_clip_tool_result`）が動かないことを確かめる。
"""
from __future__ import annotations

import json

from sherpa import compare_docs, store
from sherpa import mcp_server as M
from sherpa import mcp_result_clip as RC
from sherpa.parts.read.kb_tools import dispatch as TD
from sherpa import scope_sel

_BUDGET = 30000


def _bytes(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def _world(monkeypatch, tmp_path, world: str, files: dict, rag: dict | None = None) -> None:
    """資料（`files`）と派生の rag.md（`rag`）を tmp 配下に置き、DB を使わない world にする。"""
    kb, derived = tmp_path / "kb", tmp_path / "derived"
    for root, entries in ((kb / world, files), (derived / world / "rag", rag or {})):
        for rel, content in entries.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
    monkeypatch.setenv("SHERPA_KB_DIR", str(kb))
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(derived))
    monkeypatch.setenv("SHERPA_MCP_PATH_RULES", json.dumps({world: []}))
    monkeypatch.delenv("SHERPA_USE_FIXTURES", raising=False)
    monkeypatch.delenv("SHERPA_MCP_WORLD_ROOT", raising=False)
    monkeypatch.setenv("SHERPA_MCP_WORLD", world)
    monkeypatch.setattr(store, "get_world", lambda world_id: None)
    monkeypatch.setattr(store, "get_world_root", lambda world_id: None)


def _mcp_call(monkeypatch, tmp_path, name: str, args: dict) -> tuple[dict, list]:
    """MCP の道具の入口を通して呼び、返った本文と事実の `limits` を返す。"""
    log_dir = tmp_path / "toolcalls"
    monkeypatch.setenv("SHERPA_MCP_CALL_LOG_DIR", str(log_dir))
    monkeypatch.setenv("SHERPA_MCP_TURN_ID", "t1")
    monkeypatch.setenv("SHERPA_MCP_TOOL_BUDGET_BYTES", str(_BUDGET))
    resp = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    body = json.loads(resp["result"]["content"][0]["text"])
    rows = [json.loads(x) for p in sorted(log_dir.glob("calls-*.jsonl"))
            for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
    limits = [f for r in rows for f in (r.get("facts") or {}).get("limits", [])]
    return body, limits


# ---- 見出しの一覧 ----

_QUOTED_TITLE = ('"引用\\' * 60)[:300]  # 1 文字ごとのエスケープで JSON が膨らむ題名（上限 300 文字ちょうど）


def test_doc_outline_over_budget_drops_headings_and_stays_readable(monkeypatch, tmp_path):
    _world(monkeypatch, tmp_path, "outline-fit", {"doc.md": "\n".join(f"# {_QUOTED_TITLE}" for _ in range(250))})
    res, docs, _, _ = TD.run_tool("doc_outline", {"doc_id": "doc.md"}, "outline-fit", scope_sel.ALL,
                                  tool_result_max_bytes=_BUDGET)
    assert _bytes(res) <= _BUDGET
    assert res["count"] == 250 and 0 < len(res["headings"]) < 200 and res["headings"][0]["line"] == 1
    assert res["truncated"] is True and res["byte_clipped"] is True and docs == {"doc.md"}
    monkeypatch.setenv("SHERPA_MCP_TOOL_BUDGET_BYTES", str(_BUDGET))
    assert RC._clip_tool_result(res, name="doc_outline", args={}) == (res, False)


def test_doc_outline_over_budget_through_mcp_is_not_reclipped_and_records_the_clip(monkeypatch, tmp_path):
    _world(monkeypatch, tmp_path, "outline-fit-mcp", {"doc.md": "\n".join(f"# {_QUOTED_TITLE}" for _ in range(250))})
    body, limits = _mcp_call(monkeypatch, tmp_path, "doc_outline", {"doc_id": "doc.md"})
    assert body["count"] == 250 and body["headings"] and body["byte_clipped"] is True and "text" not in body
    assert _bytes(body) <= _BUDGET and M._ctx().outer_clipped is False
    assert "tool_result_clipped" in limits


def test_doc_outline_under_budget_is_unchanged(monkeypatch, tmp_path):
    lines = ["前書き"] + [f"{'#' * (1 + i % 3)} 見出し{i}" for i in range(150)]
    _world(monkeypatch, tmp_path, "outline-small", {"doc.md": "\n".join(lines)})
    res, _, _, _ = TD.run_tool("doc_outline", {"doc_id": "doc.md"}, "outline-small", scope_sel.ALL,
                               tool_result_max_bytes=_BUDGET)
    expected = {"doc_id": "doc.md", "total_lines": 151, "count": 150,
                "headings": [{"line": i + 2, "level": 1 + i % 3, "title": f"見出し{i}"} for i in range(150)],
                "truncated": False}
    assert json.dumps(res, ensure_ascii=False) == json.dumps(expected, ensure_ascii=False)


# ---- 資料の比較 ----

def _compare_world(monkeypatch, tmp_path, world: str, n_lines: int) -> dict:
    left = "<!-- chunk:a1 -->\n" + "".join(f'旧 "値{i}" \\ パス\t列\n' for i in range(n_lines))
    right = "<!-- chunk:b1 -->\n" + "".join(f'新 "値{i}" \\ パス\t列\n' for i in range(n_lines))
    _world(monkeypatch, tmp_path, world, {"g1/設計.md": "x\n", "g2/設計.md": "y\n"},
           rag={"g1/設計.md.rag.md": left, "g2/設計.md.rag.md": right})
    return {"left_doc_id": "g1/設計.md", "right_doc_id": "g2/設計.md"}


def test_compare_documents_over_budget_clips_diff_to_the_final_json(monkeypatch, tmp_path):
    args = _compare_world(monkeypatch, tmp_path, "compare-fit", 2000)
    full = compare_docs.compare("compare-fit", args, scope_paths=scope_sel.ALL)
    assert full["status"] == "comparable" and _bytes(full) > _BUDGET
    res, docs, _, _ = TD.run_tool("compare_documents", args, "compare-fit", scope_sel.ALL, tool_result_max_bytes=_BUDGET)
    assert _bytes(res) <= _BUDGET
    assert res["status"] == "comparable" and res["compare_conditions"] == full["compare_conditions"]
    assert full["diff"].startswith(res["diff"]) and len(res["diff"]) > _BUDGET // 4
    assert res["truncated"] is True and res["byte_clipped"] is True and docs == {"g1/設計.md", "g2/設計.md"}
    monkeypatch.setenv("SHERPA_MCP_TOOL_BUDGET_BYTES", str(_BUDGET))
    assert RC._clip_tool_result(res, name="compare_documents", args=args) == (res, False)


def test_compare_documents_over_budget_through_mcp_is_not_reclipped_and_records_the_clip(monkeypatch, tmp_path):
    args = _compare_world(monkeypatch, tmp_path, "compare-fit-mcp", 2000)
    body, limits = _mcp_call(monkeypatch, tmp_path, "compare_documents", args)
    assert body["status"] == "comparable" and body["diff"] and body["byte_clipped"] is True and "text" not in body
    assert _bytes(body) <= _BUDGET and M._ctx().outer_clipped is False
    assert limits == ["tool_result_clipped"]


def test_compare_documents_under_budget_is_unchanged(monkeypatch, tmp_path):
    args = _compare_world(monkeypatch, tmp_path, "compare-small", 20)
    full = compare_docs.compare("compare-small", args, scope_paths=scope_sel.ALL)
    assert full["status"] == "comparable" and full["diff"]
    res, _, _, _ = TD.run_tool("compare_documents", args, "compare-small", scope_sel.ALL, tool_result_max_bytes=_BUDGET)
    assert json.dumps(res, ensure_ascii=False) == json.dumps(full, ensure_ascii=False)
