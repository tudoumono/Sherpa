from __future__ import annotations

import json
import re

import pytest
from mock_api import install_api_mocks

expect = pytest.importorskip("playwright.sync_api").expect

ON = re.compile(r"\bon\b")
DOC = "4期/02_設計/01_基本設計/税計算仕様書.md"
Q_IMPACT = "消費税率を変えたい。影響は？"
SSE = {"Content-Type": "text/event-stream"}


def _open(page, base, path="/chat.html", **mocks):
    records = install_api_mocks(page, **mocks)
    page.goto(f"{base}{path}")
    return records


def _send(page, text, key=None):
    page.locator("#input").fill(text)
    if key:
        page.locator("#input").press(key)
    else:
        page.locator("#send").click()


def _ask(page, text=Q_IMPACT):
    _send(page, text)
    expect(page.locator("#rt")).to_contain_text("完了")


def _pick_all_scope(page):
    """全体を選択済みなら解除せず、ほかの範囲からは全体に戻す。"""
    page.locator("#scopebtn").click()
    row = page.locator("#scopepanel [data-scope-all]")
    if not ON.search(row.get_attribute("class") or ""):
        row.click()
    expect(page.locator("#scopelabel")).to_have_text("全体")
    page.locator("#scopebtn").click()


def _clear_all_scope(page):
    expect(page.locator("#scopelabel")).to_have_text("全体")
    page.locator("#scopebtn").click()
    page.locator("#scopepanel [data-scope-all]").click()
    expect(page.locator("#scopelabel")).to_have_text("未選択")
    page.locator("#scopebtn").click()


def _open_conv(page, n):
    page.evaluate(f"window.__sherpaChatTest.openConversation({n})")


def _answer_events(answer, conv=101):
    return [{"type": "answer", "conversation_id": conv, "message": {"answer": answer}}]


def _sse_body(events):
    return "".join(f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events)


def _fulfill_json(route, body, status=200):
    route.fulfill(status=status, content_type="application/json", body=json.dumps(body, ensure_ascii=False))
