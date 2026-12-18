"""回答への評価の画面の、調べ方（回答の種類）の表示名を今の文言のまま固定する。"""
from __future__ import annotations

import json

from mock_api import install_api_mocks
from playwright.sync_api import expect

_MODES = ["investigate", "author", "impact", "qa", "troubleshoot", "chat", "clarify", "unknown", "zzz"]
_LABELS = ["調べる", "作る", "影響分析", "仕様問い合わせ", "トラブルシュート", "素の会話", "clarify", "不明", "zzz"]


def _summary():
    return {"rated": 9, "up": 5, "down": 4, "truncated": False, "max_rows": 0, "tags": [],
            "by_mode": [{"mode": m, "up": 1, "down": 0} for m in _MODES] + [{"mode": None, "up": 0, "down": 1}],
            "by_provider": [], "daily": []}


def _items():
    rows = [{"id": i + 1, "created_at": "2026-08-31T10:00:00+00:00",
             "user": {"uid": "sato", "display_name": "佐藤 太郎"}, "rating": "up", "tags": [],
             "comment": "", "question_head": f"質問{i}", "mode": m, "provider": "codex",
             "completion": "complete", "duration_ms": 1200} for i, m in enumerate(_MODES + [None])]
    return {"items": rows, "next_before": None}


def _fulfill(body):
    text = json.dumps(body, ensure_ascii=False)
    return lambda route: route.fulfill(status=200, content_type="application/json", body=text)


def test_feedback_mode_labels(page, web_base_url):
    install_api_mocks(page)
    page.route("**/admin/feedback/summary?**", _fulfill(_summary()))
    page.route("**/admin/feedback/items?**", _fulfill(_items()))
    page.goto(f"{web_base_url}/feedback.html")
    rows = page.locator("#mode-box tr")
    expect(rows).to_have_count(len(_MODES) + 1)
    assert [r.locator("td").first.text_content() for r in rows.all()] == _LABELS + ["—"]
    items = page.locator("#items-tbody tr")
    expect(items).to_have_count(len(_MODES) + 1)
    assert [r.locator("td").nth(6).text_content() for r in items.all()] == _LABELS + ["—"]
