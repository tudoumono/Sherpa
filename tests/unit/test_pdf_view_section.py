"""道具のサーバーで、ページの画像・縮小一覧の結果に「この回答で画像として開いた数」と区切りの知らせが付く形。道具の本体は偽物。"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading

import pytest

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")

from sherpa import mcp_context, mcp_server as M, mcp_view_record as V  # noqa: E402
from sherpa.mcp_http import keys as K  # noqa: E402
from sherpa.store import mcp_keys  # noqa: E402

pytestmark = pytest.mark.unit


def _page_result(args: dict) -> dict:
    page = int(args["page"])
    region = "-".join(f"{int(v * 10000):04d}" for v in args["region"]) if args.get("region") else "full"
    dpi = int(args.get("dpi") or 150)
    return {"doc_id": args["doc_id"], "page": page, "total_pages": 12, "printed_page": None,
            "path": f"/derived/{args['doc_id']}.pages/p{page:04d}.0123456789abcdef.d{dpi}.{region}.v1.png",
            "width": 1240, "height": 1754, "dpi": dpi, "rotation": 0, "region": args.get("region"), "cache": "miss",
            "size_bytes": 1000, "next": "開き方"}


def _fake_run_tool(name, args, world, scope, **kw):
    if name == "pdf_page_image":
        if args.get("page") == 99:
            return {"error": "ページの範囲の外です", "error_code": "pdf_page_image_page_out_of_range"}, set(), [], []
        return _page_result(args), set(), [], []
    if name == "pdf_thumbnails":
        return {"doc_id": args["doc_id"], "total_pages": 12, "pages": list(range(1, 13)),
                "path": f"/derived/{args['doc_id']}.pages/p0001.0123456789abcdef.d400.sheet-ab12.v1.png"}, set(), [], []
    return {"text": "本文"}, set(), [], []


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("SHERPA_MCP_WORLD", "v1")
    for name in ("SHERPA_MCP_SCOPE", "SHERPA_MCP_LAYER", "SHERPA_MCP_TOOLSET", "SHERPA_MCP_IMAGE_INPUT", V.SECTION_PAGES_ENV,
                 "SHERPA_MCP_CALL_LOG_DIR", "SHERPA_MCP_LEDGER_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(M.tool_dispatch, "run_tool", _fake_run_tool)


def _call(ctx, name: str, args: dict) -> tuple[dict, bool]:
    resp = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}, ctx)
    return json.loads(resp["result"]["content"][0]["text"]), resp["result"]["isError"]


def _ctx(**env) -> mcp_context.McpContext:
    return mcp_context.McpContext({"SHERPA_MCP_WORLD": "v1", **env})


def test_only_the_5th_and_10th_page_carry_the_notice_and_nothing_is_marked_truncated():
    ctx = _ctx()
    out = [_call(ctx, "pdf_page_image", {"doc_id": "a.pdf", "page": p})[0] for p in range(1, 11)]
    assert [o["viewed"]["in_answer"] for o in out] == list(range(1, 11))
    assert [n + 1 for n, o in enumerate(out) if o.get("section_reached")] == [5, 10]
    assert out[4]["next_page"] == 6 and out[4]["not_viewed"] == "6-12" and out[4]["notice"] == V.SECTION_NOTICE.format(n=5)
    assert out[9]["next_page"] == 11 and out[9]["viewed"] == {"in_answer": 10, "section_pages": 5, "this_doc": "1-10"}
    assert not any("truncated" in o for o in out)
    assert out[4]["path"] == _page_result({"doc_id": "a.pdf", "page": 5})["path"]


def test_the_same_image_is_not_counted_and_other_regions_failures_and_tools_add_nothing():
    ctx = _ctx()
    _call(ctx, "pdf_page_image", {"doc_id": "a.pdf", "page": 1})
    again, _ = _call(ctx, "pdf_page_image", {"doc_id": "a.pdf", "page": 1})
    assert again["already_viewed"] is True and again["viewed"]["in_answer"] == 1
    zoom, _ = _call(ctx, "pdf_page_image", {"doc_id": "a.pdf", "page": 1, "region": [0, 0, 0.5, 0.5], "dpi": 200})
    assert "already_viewed" not in zoom and zoom["viewed"]["in_answer"] == 1
    failed, is_error = _call(ctx, "pdf_page_image", {"doc_id": "a.pdf", "page": 99})
    assert is_error and "viewed" not in failed
    other, _ = _call(ctx, "read_doc", {"doc_id": "a.md"})
    assert "viewed" not in other
    sheet, _ = _call(ctx, "pdf_thumbnails", {"doc_id": "a.pdf"})
    assert sheet["viewed"] == {"in_answer": 2, "section_pages": 5, "this_doc": "1"}
    assert ctx.view_record.count == 2


def test_the_section_size_comes_from_the_context_and_falls_back_to_5():
    two = _ctx(**{V.SECTION_PAGES_ENV: "2"})
    told = [_call(two, "pdf_page_image", {"doc_id": "a.pdf", "page": p})[0].get("section_reached") for p in (1, 2, 3, 4)]
    assert told == [None, True, None, True]
    for raw in ("", "0", "x"):
        out = _call(_ctx(**{V.SECTION_PAGES_ENV: raw}), "pdf_page_image", {"doc_id": "a.pdf", "page": 1})[0]
        assert out["viewed"]["section_pages"] == 5


def test_the_pool_child_gets_no_record_and_the_parent_counts(monkeypatch):
    """道具の本体を別の所（プロセスのプール）で動かすときも、渡すのは道具の引数だけで、数えるのは窓口の親。"""
    seen: list = []

    def hook(name, args, world, scope, **kw):
        seen.append((name, dict(args), sorted(kw)))
        return _fake_run_tool(name, args, world, scope)

    monkeypatch.setattr(M.tool_dispatch, "run_tool", lambda *a, **kw: pytest.fail("親で道具を動かした"))
    ctx = _ctx()
    ctx.run_tool_hook = hook
    out = [_call(ctx, "pdf_page_image", {"doc_id": "a.pdf", "page": p})[0] for p in range(1, 6)]
    assert out[4]["section_reached"] is True and ctx.view_record.count == 5
    assert all("view_record" not in kw and not any("view" in k for k in kw) for _n, _a, kw in seen)


def test_the_debug_entry_uses_the_record_of_its_own_context(monkeypatch):
    monkeypatch.setattr(mcp_context.DEFAULT, "view_record", V.ViewRecord())
    for page in range(1, 6):
        resp = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": "pdf_page_image", "arguments": {"doc_id": "a.pdf", "page": page}}})
    assert json.loads(resp["result"]["content"][0]["text"])["section_reached"] is True
    assert mcp_context.DEFAULT.view_record.count == 5


@pytest.fixture()
def registry(monkeypatch):
    """鍵の台帳（DB）だけを偽物にした文脈の表。鍵 `k1` が生きている。"""
    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)
    monkeypatch.setattr(mcp_keys, "lookup_key", lambda token: {
        "id": 1, "user_id": "u", "world": "v1", "expires_at": expires,
        "context": {"SHERPA_MCP_WORLD": "v1"}} if token == "k1" else None)
    monkeypatch.setattr(mcp_keys, "live_key_ids", lambda ids: set(ids) & {1})
    return K.ContextRegistry()


def test_sessions_and_attempts_of_one_key_add_up(registry):
    parent, child, again = (registry.entry_for("k1", 1, s, n) for s, n in (("s-parent", 1), ("s-child", 1), ("s-parent", 2)))
    out = []
    for entry, page in ((parent, 1), (child, 2), (again, 3), (child, 4), (parent, 5)):
        with entry.lock:
            out.append(_call(entry.ctx, "pdf_page_image", {"doc_id": "a.pdf", "page": page})[0])
    assert [o["viewed"]["in_answer"] for o in out] == [1, 2, 3, 4, 5]
    assert [bool(o.get("section_reached")) for o in out] == [False, False, False, False, True]
    assert out[4]["viewed"]["this_doc"] == "1-5"


def test_parallel_calls_from_sessions_of_one_key_tell_each_section_exactly_once(registry):
    entries = [registry.entry_for("k1", 1, f"s{n}", 1) for n in range(6)]
    outs: list[dict] = []
    start = threading.Barrier(len(entries))

    def work(n: int):
        start.wait()
        for i in range(10):
            page = i + 1 if n % 2 else 100 + n * 10 + i   # 奇数番の 3 本は同じ 10 ページを取り合う
            with entries[n].lock:
                outs.append(_call(entries[n].ctx, "pdf_page_image", {"doc_id": "a.pdf", "page": page})[0])

    threads = [threading.Thread(target=work, args=(n,)) for n in range(len(entries))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert entries[0].ctx.view_record.count == 10 + 3 * 10
    assert sorted(o["viewed"]["in_answer"] for o in outs if o.get("section_reached")) == [5, 10, 15, 20, 25, 30, 35, 40]


def _logged_call(tmp_path, tag: str, annotate: bool) -> tuple[dict, dict]:
    log_dir = tmp_path / f"calls-{tag}"
    ctx = _ctx(SHERPA_MCP_CALL_LOG_DIR=str(log_dir), SHERPA_MCP_TURN_ID="t1", **{V.SECTION_PAGES_ENV: "1"})
    with pytest.MonkeyPatch.context() as mp:
        if not annotate:
            mp.setattr(M.mcp_view_record, "annotate", lambda record, name, result, section=None: result)
        out, _ = _call(ctx, "pdf_page_image", {"doc_id": "a.pdf", "page": 3})
    rows = [json.loads(line) for path in sorted(log_dir.glob("calls-*.jsonl"))
            for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    row = {k: v for k, v in rows[0].items() if k not in ("ts", "duration_ms", "call_id", "proc", "seq")}
    return out, row


def test_the_notice_does_not_change_the_call_log_row(tmp_path):
    told, told_row = _logged_call(tmp_path, "told", True)
    plain, plain_row = _logged_call(tmp_path, "plain", False)
    assert told["section_reached"] is True and "section_reached" not in plain
    assert told_row == plain_row and "limits" not in json.dumps(told_row, ensure_ascii=False)


@pytest.mark.parametrize("saved, pages", [
    ({"pdf_image_section_pages": 7}, 7), ({"pdf_image_section_pages": 1}, 1), ({"pdf_image_section_pages": 50}, 50),
    ({}, 5), ({"pdf_image_section_pages": None}, 5), ({"pdf_image_section_pages": 0}, 5), ({"pdf_image_section_pages": 51}, 5),
    ({"pdf_image_section_pages": True}, 5), ({"pdf_image_section_pages": "7"}, 5), ("broken", 5),
])
def test_the_saved_section_size_is_passed_to_the_tool_server_only_when_it_is_not_the_default(saved, pages):
    assert V.effective_section_pages(saved) == pages
    assert V.mcp_env(saved) == ({} if pages == 5 else {V.SECTION_PAGES_ENV: str(pages)})


_LONG_DOC = "設計書/" + "共通/" * 6 + "長い名前の詳細設計書_" * 4 + ".pdf"


def test_the_noticed_result_comes_back_whole_under_the_smallest_budget(tmp_path, monkeypatch):
    """管理画面で選べる下限の予算でも、知らせの付いた結果が外側の切り詰めに置き換わらない（打ち切りの事実も残らない）。"""
    def run_tool(name, args, world, scope, **kw):
        page = int(args["page"])
        return {**_page_result({"doc_id": _LONG_DOC, "page": page}), "total_pages": 120, "printed_page": str(page),
                "path": f"/srv/app/data/derived/kb_main/rag/{_LONG_DOC}.pages/p{page}.0123456789abcdef.d150.full.v2.png",
                "size_bytes": 345678}, set(), [], []

    monkeypatch.setattr(M.tool_dispatch, "run_tool", run_tool)
    ctx = _ctx(SHERPA_MCP_TOOL_BUDGET_BYTES="1024")
    for page in (1, 3, 7, 9, 5):
        out, is_error = _call(ctx, "pdf_page_image", {"doc_id": _LONG_DOC, "page": page})
    assert not is_error and out["section_reached"] is True and out["path"].endswith("p5.0123456789abcdef.d150.full.v2.png")
    assert "truncated" not in out and "limits" not in ctx.call_facts and ctx.outer_clipped is False


_WORST_DOC = '"' * 4096   # パスの上限（4,096 バイト）いっぱいで、JSON で 2 倍になる文字
_WORST_PATH = "/" + '"' * 4095
_WORST_TEXT = "\x01" * 10_000   # JSON で 6 倍になる文字


def _worst(name, args, world, scope, **kw):
    if name == "pdf_page_image":
        return {**_page_result({"doc_id": "x.pdf", "page": args["page"]}), "doc_id": _WORST_DOC, "path": f"{_WORST_PATH}{args['page']}",
                "total_pages": 99_999, "printed_page": _WORST_TEXT, "region": [0.0, 0.0, 1.0, 1.0],
                "downscaled": True, "dpi_clamped": True}, set(), [], []
    return {"doc_id": _WORST_DOC, "total_pages": 99_999, "pages": list(range(99_976, 100_000)), "path": _WORST_PATH + "sheet",
            "width": 4000, "height": 4000, "layout": {"cols": 4, "rows": 6, "cell": [800, 1132]},
            "cells": [{"page": 99_976 + i, "col": i % 4 + 1, "row": i // 4 + 1} for i in range(24)], "cache": "miss",
            "size_bytes": 10_485_760, "next": "開き方", "pages_remaining": 0, "next_pages": "99976-99999",
            "pages_ignored": [_WORST_TEXT] * 20, "pages_ignored_total": 99_999, "pages_capped": 24, "downscaled": True}, set(), [], []


def test_the_two_results_stay_within_the_reader_budget_at_their_worst(monkeypatch):
    """切り詰めにかけない 2 本の結果は、最悪の形（パスの上限・長いページの名前・数の多い範囲・長い不正な指定）でも原本読取の予算より小さい。"""
    monkeypatch.setattr(M.tool_dispatch, "run_tool", _worst)
    ctx = _ctx(**{V.SECTION_PAGES_ENV: "1"})   # 毎回、区切りの知らせと見ていないページの範囲が付く
    for page in range(1, 99, 2):                                       # とびとびに 49 ページを開いて範囲の数を増やす
        _call(ctx, "pdf_page_image", {"doc_id": "x.pdf", "page": 99_999 - page})
    sizes = {}
    for name, args in (("pdf_page_image", {"doc_id": "x.pdf", "page": 1}), ("pdf_thumbnails", {"doc_id": "x.pdf"})):
        resp = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}, ctx)
        text = resp["result"]["content"][0]["text"]
        sizes[name] = len(text.encode("utf-8"))
        out = json.loads(text)
        assert "truncated" not in out and out["viewed"]["this_doc_capped"] is True and out["not_viewed_capped"] is True, name
        assert out["viewed"]["this_doc"].count(",") == out["not_viewed"].count(",") == V.RANGES_CAP - 1
    page_out = json.loads(M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "pdf_page_image", "arguments": {"doc_id": "x.pdf", "page": 1}}}, ctx)["result"]["content"][0]["text"])
    assert page_out["printed_page"] == _WORST_TEXT[:V.TEXT_CAP] and page_out["printed_page_capped"] is True
    sheet = json.loads(M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "pdf_thumbnails", "arguments": {"doc_id": "x.pdf"}}}, ctx)["result"]["content"][0]["text"])
    assert sheet["pages_ignored"] == [_WORST_TEXT[:V.TEXT_CAP]] * 20 and sheet["pages_ignored_capped"] is True
    assert max(sizes.values()) <= 30_000


def test_a_failed_sheet_is_not_counted_and_its_long_ignored_specs_are_cut():
    rec = V.ViewRecord()
    failed = {"error": "ページ指定が不正または範囲外です（総ページ数 3）", "pages_ignored": [_WORST_TEXT, "x"]}
    out = V.annotate(rec, V.SHEET_TOOL, failed)
    assert out["pages_ignored"] == [_WORST_TEXT[:V.TEXT_CAP], "x"] and out["pages_ignored_capped"] is True
    assert "viewed" not in out and rec.count == 0
    short = {"error": "x", "pages_ignored": ["abc"]}
    assert V.annotate(rec, V.SHEET_TOOL, short) is short
