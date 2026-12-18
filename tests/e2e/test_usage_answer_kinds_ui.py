"""利用統計の画面の回答の種類ごとの棒と凡例（文言・並び・色）を、今の見た目のまま固定する。"""
from __future__ import annotations

import json

from mock_api import USAGE_STATS_DEFAULT, install_api_mocks
from playwright.sync_api import expect

_LENS = {"chat": 1, "troubleshoot": 2, "qa": 3, "impact": 4, "author": 5, "investigate": 6, "clarify": 7, "zzz": 8}


def _open_detail(page, web_base_url, lens):
    stats = json.loads(json.dumps(USAGE_STATS_DEFAULT))
    stats["users"][0]["lens"] = lens
    install_api_mocks(page, usage_stats=stats)
    page.goto(f"{web_base_url}/usage.html")
    page.get_by_role("tab", name="利用者", exact=True).click()
    row = page.locator("#usage-tbody tr.u-row", has_text="admin").first
    row.click()
    detail = page.locator("#usage-tbody tr.u-detail").first
    expect(detail).to_be_visible()
    return detail


def _colors(page, selector, var_names):
    """最初の利用者の詳細の中の要素の計算後の背景色と、同じ場所で CSS 変数を解決した色の組。"""
    return page.evaluate("""([sel, vars]) => {
      const root = document.querySelector('#usage-tbody tr.u-detail');
      const els = [...root.querySelectorAll(sel)];
      return els.map((el, i) => {
        const probe = document.createElement('span');
        probe.style.background = `var(${vars[i]})`;
        el.parentNode.appendChild(probe);
        const want = getComputedStyle(probe).backgroundColor;
        probe.remove();
        return [getComputedStyle(el).backgroundColor, want];
      });
    }""", [selector, var_names])


_VARS = ["--accent", "--ok", "--accent", "--ok", "--warn", "--ink-3"]
_ORDER = ["investigate", "author", "impact", "qa", "troubleshoot", "chat"]


def test_usage_lens_legend_order_and_labels(page, web_base_url):
    detail = _open_detail(page, web_base_url, _LENS)
    assert detail.locator(".lenslegend .item").all_text_contents() == [
        "調べる 6件", "作る 5件", "影響分析 4件", "仕様問い合わせ 3件", "トラブルシュート 2件", "素の会話 1件"]


def test_usage_lens_bar_order_titles_and_colors(page, web_base_url):
    detail = _open_detail(page, web_base_url, _LENS)
    segs = detail.locator(".lensbar .seg")
    expect(segs).to_have_count(6)
    assert [s.get_attribute("class") for s in segs.all()] == [f"seg seg-{k}" for k in _ORDER]
    assert [s.get_attribute("title") for s in segs.all()] == [
        "調べる: 6件", "作る: 5件", "影響分析: 4件", "仕様問い合わせ: 3件", "トラブルシュート: 2件", "素の会話: 1件"]
    colors = _colors(page, ".lensbar .seg", _VARS)
    assert len(colors) == 6
    for (got, want), k in zip(colors, _ORDER):
        assert got == want, k
    dots = _colors(page, ".lenslegend .dot", _VARS)
    assert len(dots) == 6
    for (got, want), k in zip(dots, _ORDER):
        assert got == want, k
    # 変数ごとに色が違う（同じ色どうしの比べで素通りしない）
    assert len({w for _, w in colors}) == 4


def test_usage_lens_bar_skips_zero_counts(page, web_base_url):
    detail = _open_detail(page, web_base_url, {"impact": 2, "chat": 1, "author": 0})
    segs = detail.locator(".lensbar .seg")
    expect(segs).to_have_count(2)
    assert [s.get_attribute("class") for s in segs.all()] == ["seg seg-impact", "seg seg-chat"]
    assert detail.locator(".lenslegend .item").all_text_contents() == [
        "調べる 0件", "作る 0件", "影響分析 2件", "仕様問い合わせ 0件", "トラブルシュート 0件", "素の会話 1件"]
