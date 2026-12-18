"""道具の結果の大きさの変更の、敵対レビュー 6 巡目の指摘の再現の試験。"""
from __future__ import annotations

import json
import os
import time

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")
os.environ["SHERPA_MCP_WORLD"] = "v1"
from sherpa import doc_ledger, mcp_result_clip
from sherpa.parts.read.kb_tools import missing_doc


def _rows(names):
    return [{"name": n, "doctype": "設計書", "branch": "document", "status": "ready"} for n in names]


def test_the_first_ledger_query_stays_inside_the_selected_scope(monkeypatch):
    asked = []
    monkeypatch.setattr(doc_ledger, "ledger_rows",
                        lambda world, *, prefixes=None, deadline: asked.append(prefixes) or _rows(["A/C/兄弟.md"]))
    assert missing_doc.invalid_doc_result("v1", "A/B", ["A/B"], None, deadline=None) == {
        "error": missing_doc.INVALID_DOC_MESSAGE}
    assert asked == []


def test_the_deadline_is_checked_while_counting(monkeypatch):
    monkeypatch.setattr(doc_ledger, "ledger_rows",
                        lambda world, *, prefixes=None, deadline: _rows([f"A/資料{i:03d}.md" for i in range(200)]))
    clock = iter(range(10_000))
    monkeypatch.setattr(missing_doc.time, "monotonic", lambda: float(next(clock)))   # 呼ぶたびに 1 秒進む（5 秒の期限は集計の途中で切れる）
    assert missing_doc.invalid_doc_result("v1", "A/無い.md", ["A"], None, deadline=None) == {
        "error": missing_doc.INVALID_DOC_MESSAGE}


def test_the_notice_says_the_name_is_not_in_the_ledger(monkeypatch):
    monkeypatch.setattr(doc_ledger, "ledger_rows", lambda world, *, prefixes=None, deadline: _rows(["A/a.md"]))
    got = missing_doc.invalid_doc_result("v1", "A/無い.md", ["A"], None, deadline=time.monotonic() + 30)
    assert got["notice"].startswith("文書台帳にこの名前の資料はありません")


def _grep(n_body, n_ocr, next_offset):
    body = [{"doc_id": f"src/b{i}.cbl", "line": i + 1, "text": "x" * 300} for i in range(n_body)]
    ocr = [{"doc_id": f"img/o{i}.png", "line": 1, "text": "y" * 300, "source": "ocr"} for i in range(n_ocr)]
    out = {"hits": body + ocr, "truncated": True}
    if next_offset is not None:
        out["next_offset"] = next_offset
    return out


def _budget_for(result, keep):
    return len(json.dumps({**result, "hits": result["hits"][:keep], "ocr_hits_clipped": 9, "next_offset": 99},
                          ensure_ascii=False).encode("utf-8")) + 5


def test_a_cut_inside_the_ocr_hits_keeps_the_body_continuation_and_counts_the_ocr_cut():
    result = _grep(3, 3, next_offset=3)
    out, clipped = mcp_result_clip._clip_tool_result(result, "ripgrep_search", {"query": "x"},
                                                     max_bytes=_budget_for(result, 4))
    assert clipped and len(out["hits"]) == 4
    assert out["next_offset"] == 3 and out["ocr_hits_clipped"] == 2


def test_a_cut_inside_the_body_hits_counts_only_body_hits_and_all_ocr_hits_as_cut():
    result = _grep(3, 3, next_offset=3)
    out, _ = mcp_result_clip._clip_tool_result(result, "ripgrep_search", {"query": "x"},
                                               max_bytes=_budget_for(result, 2))
    assert len(out["hits"]) == 2 and out["next_offset"] == 2 and out["ocr_hits_clipped"] == 3


def test_the_climb_stops_at_the_last_folder_it_counted(monkeypatch):
    monkeypatch.setattr(doc_ledger, "ledger_rows",
                        lambda world, *, prefixes=None, deadline: [r for r in _rows(["A/existing.md"])
                                                                   if not prefixes or r["name"].startswith(prefixes[0] + "/")])
    got = missing_doc.invalid_doc_result("v1", "A/B/C/D/E/missing.md", missing_doc.scope_sel.ALL, None,
                                         deadline=time.monotonic() + 30)["same_folder"]
    assert got["folder"] == "A/B" and (got["count"], got["folder_count"]) == (0, 0)   # 集計したフォルダと件数がそろう
