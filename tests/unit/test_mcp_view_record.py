"""1 つの回答で画像として開いたページの記録（数え方・区切りの知らせ・鍵ごとに 1 つ）。DB は使わない（鍵の台帳は偽物）。"""
from __future__ import annotations

import datetime as dt
import threading

import pytest

from sherpa import mcp_context, mcp_view_record as V
from sherpa.mcp_http import keys as K
from sherpa.store import mcp_keys

pytestmark = pytest.mark.unit


def _page(doc: str, page: int, *, total: int = 30, variant: str = "d150.full") -> dict:
    return {"doc_id": doc, "page": page, "total_pages": total, "path": f"/derived/{doc}.pages/p{page:04d}.{variant}.png",
            "cache": "miss", "next": "開き方"}


def _sheet(doc: str, pages: list[int], *, total: int = 30) -> dict:
    return {"doc_id": doc, "total_pages": total, "pages": pages, "path": f"/derived/{doc}.pages/p{pages[0]:04d}.sheet-{len(pages)}.png"}


def test_page_ranges_compacts_runs():
    assert V.page_ranges([]) == ""
    assert V.page_ranges([9, 1, 2, 3, 5, 4, 9]) == "1-5,9"
    assert V.page_ranges({7, 3, 11, 12}) == "3,7,11-12"


def test_counts_kinds_of_doc_and_page_and_tells_the_section_exactly_when_reached():
    rec = V.ViewRecord()
    out = [V.annotate(rec, V.PAGE_TOOL, _page("a.pdf", p)) for p in (1, 2, 3, 4)]
    assert [o["viewed"]["in_answer"] for o in out] == [1, 2, 3, 4]
    assert not any("section_reached" in o or "notice" in o or "already_viewed" in o for o in out)
    assert out[3]["viewed"] == {"in_answer": 4, "section_pages": 5, "this_doc": "1-4"}
    assert list(out[0])[:6] == list(_page("a.pdf", 1))  # 今ある欄の並びは変えず、後ろに足す
    # 同じ画像は数えず印を付ける。同じページの別の領域・別の dpi は数を増やさず、印も付けない
    again = V.annotate(rec, V.PAGE_TOOL, _page("a.pdf", 2))
    assert again["already_viewed"] is True and again["viewed"]["in_answer"] == 4 and again["path"] == out[1]["path"]
    zoom = V.annotate(rec, V.PAGE_TOOL, _page("a.pdf", 2, variant="d200.r0000-0000-5000-5000"))
    assert "already_viewed" not in zoom and zoom["viewed"]["in_answer"] == 4
    # 別の資料の同じページ番号は別に数える。5 つ目で区切り
    fifth = V.annotate(rec, V.PAGE_TOOL, _page("b.pdf", 2, total=3))
    assert fifth["section_reached"] is True and fifth["viewed"] == {"in_answer": 5, "section_pages": 5, "this_doc": "2"}
    assert fifth["next_page"] == 3 and fifth["not_viewed"] == "1,3"
    assert fifth["notice"] == V.SECTION_NOTICE.format(n=5) and "truncated" not in fifth
    # 区切りの後は止めない。次の倍数でまた知らせる。区切りに達した画像をもう一度頼んでも知らせは重ねない
    assert "section_reached" not in V.annotate(rec, V.PAGE_TOOL, _page("b.pdf", 2, total=3))
    more = [V.annotate(rec, V.PAGE_TOOL, _page("a.pdf", p)) for p in (9, 10, 11, 12, 30)]
    assert ["section_reached" in o for o in more] == [False, False, False, False, True]
    assert more[4]["viewed"]["this_doc"] == "1-4,9-12,30" and more[4]["next_page"] is None
    assert more[4]["not_viewed"] == "5-8,13-29" and rec.count == 10


def test_failures_and_other_tools_are_returned_as_they_are_and_not_counted():
    rec = V.ViewRecord()
    failed = {"error": "描画に失敗しました", "error_code": "pdf_page_image_render_failed"}
    assert V.annotate(rec, V.PAGE_TOOL, failed) is failed
    other = {"doc_id": "a.pdf", "page": 1, "path": "/x.png"}
    assert V.annotate(rec, "pdf_pages", other) is other
    for broken in ({"doc_id": "a.pdf", "page": 1}, {"doc_id": "a.pdf", "page": True, "path": "/x.png"}, "text", None):
        assert V.annotate(rec, V.PAGE_TOOL, broken) is broken
    assert rec.count == 0


def test_a_sheet_counts_as_one_and_does_not_mark_its_pages_as_viewed():
    rec = V.ViewRecord()
    first = V.annotate(rec, V.SHEET_TOOL, _sheet("a.pdf", list(range(1, 13))), section_pages=2)
    assert first["viewed"] == {"in_answer": 1, "section_pages": 2, "this_doc": ""} and "section_reached" not in first
    same = V.annotate(rec, V.SHEET_TOOL, _sheet("a.pdf", list(range(1, 13))), section_pages=2)
    assert same["already_viewed"] is True and same["viewed"]["in_answer"] == 1
    page = V.annotate(rec, V.PAGE_TOOL, _page("a.pdf", 3), section_pages=2)
    assert page["section_reached"] is True and page["next_page"] == 4 and page["not_viewed"] == "1-2,4-30"
    V.annotate(rec, V.PAGE_TOOL, _page("a.pdf", 4), section_pages=2)
    sheet = V.annotate(rec, V.SHEET_TOOL, _sheet("a.pdf", list(range(13, 25))), section_pages=2)
    assert sheet["section_reached"] is True and "next_page" not in sheet and sheet["not_viewed"] == "1-2,5-30"
    assert V.annotate(rec, V.PAGE_TOOL, _page("a.pdf", 5), section_pages=0)["viewed"]["section_pages"] == 5  # 不正な数は既定


def test_parallel_calls_keep_the_count_and_tell_each_section_exactly_once():
    rec = V.ViewRecord()
    outs: list[dict] = []
    start = threading.Barrier(8)

    def work(worker: int):
        start.wait()
        for i in range(50):
            page = i if worker % 2 else 1000 + worker * 100 + i   # 奇数番の 4 本は同じ 50 ページを取り合う
            outs.append(V.annotate(rec, V.PAGE_TOOL, _page("a.pdf", page + 1, total=2000), section_pages=5))

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert rec.count == 50 + 4 * 50
    told = sorted(o["viewed"]["in_answer"] for o in outs if o.get("section_reached"))
    assert told == list(range(5, 251, 5))


@pytest.fixture()
def registry(monkeypatch):
    """鍵の台帳（DB）だけを偽物にした文脈の表。鍵 `k1`・`k2` が生きている。"""
    live = {"k1": 1, "k2": 2}
    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)

    def lookup(token):
        if token not in live:
            return None
        return {"id": live[token], "user_id": "u", "world": "w", "expires_at": expires,
                "context": {"SHERPA_MCP_PATH_RULES": '{"w": []}'}}

    monkeypatch.setattr(mcp_keys, "lookup_key", lookup)
    monkeypatch.setattr(mcp_keys, "live_key_ids", lambda ids: set(ids) & set(live.values()))
    reg = K.ContextRegistry()
    reg.live = live
    return reg


def test_one_record_per_key_shared_by_sessions_and_attempts(registry):
    a = registry.entry_for("k1", 1, "s-parent", 1)
    b = registry.entry_for("k1", 1, "s-child", 1)
    c = registry.entry_for("k1", 1, "s-parent", 2)
    other = registry.entry_for("k2", 2, "s-parent", 1)
    assert a.ctx is not b.ctx and a.ctx.view_record is b.ctx.view_record is c.ctx.view_record
    assert other.ctx.view_record is not a.ctx.view_record
    assert registry.entry_for("k1", 1, "s-parent", 1).ctx.view_record is a.ctx.view_record
    for entry, page in ((a, 1), (b, 2), (c, 3), (b, 4)):
        V.annotate(entry.ctx.view_record, V.PAGE_TOOL, _page("a.pdf", page))
    fifth = V.annotate(c.ctx.view_record, V.PAGE_TOOL, _page("a.pdf", 5))
    assert fifth["section_reached"] is True and fifth["viewed"]["this_doc"] == "1-5"
    assert other.ctx.view_record.count == 0
    assert mcp_context.McpContext({}).view_record is not mcp_context.McpContext({}).view_record  # 調べ用の入口は文脈ごと


def test_the_record_is_dropped_when_the_key_is_closed_swept_or_cleared(registry):
    registry.entry_for("k1", 1, "s1")
    registry.entry_for("k2", 2, "s1")
    assert set(registry._view_records) == {1, 2}
    registry.close_key(1)
    assert set(registry._view_records) == {2}
    with pytest.raises(PermissionError):
        registry.entry_for("k1", 1, "s2")
    assert set(registry._view_records) == {2}
    del registry.live["k2"]
    assert registry.sweep() == 1 and registry._view_records == {}
    registry.live["k3"] = 3
    registry.entry_for("k3", 3, "s1")
    registry.clear()
    assert registry._view_records == {} and len(registry) == 0
