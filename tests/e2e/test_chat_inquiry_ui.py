from __future__ import annotations

import json
import re

import mock_api
import pytest
from _chat_page import (
    DOC,
    ON,
    SSE,
    _answer_events,
    _ask,
    _clear_all_scope,
    _fulfill_json,
    _open,
    _pick_all_scope,
    _send,
    _sse_body,
    expect,
)
from mock_api import IMPACT_ANSWER, install_api_mocks

_CODEX_SETTINGS = {**mock_api.SETTINGS_RESP, "agent": "codex", "construct_id": "codex_openai"}


@pytest.mark.parametrize("width", [None, 950])
def test_inquiry_button_opens_closed_right_pane_and_scrolls(page, web_base_url, width):
    install_api_mocks(page)
    if width:
        page.set_viewport_size({"width": width, "height": 700})
    page.goto(f"{web_base_url}/chat.html")
    page.locator("#rightclose").click()
    expect(page.locator(".app")).to_have_class(re.compile(r"\brzero\b"))

    page.locator("#rightopen").click()
    expect(page.locator(".app")).not_to_have_class(re.compile(r"\brzero\b"))
    expect(page.locator("#inquiry-body")).to_be_visible()
    if width:
        right_track = page.evaluate(
            "getComputedStyle(document.documentElement).getPropertyValue('--tR')").strip()
        assert right_track not in ("", "0px")


def test_inquiry_block_closes_on_send(page, web_base_url):
    _open(page, web_base_url)
    expect(page.locator("#inquiry-body")).to_be_visible()
    expect(page.locator("#inquiry-head")).to_have_attribute("aria-expanded", "true")

    _ask(page, "TAXCALC の仕様は？")
    expect(page.locator("#inquiry-body")).to_be_hidden()
    expect(page.locator("#inquiry-head")).to_have_attribute("aria-expanded", "false")

    page.locator("#inquiry-head").click()
    expect(page.locator("#inquiry-body")).to_be_visible()

    page.goto(f"{web_base_url}/chat.html?conv=101")
    expect(page.locator("#messages")).to_contain_text("消費税率")
    expect(page.locator("#inquiry-body")).to_be_visible()


_DEPTH_DEEP_ANSWER = {
    "lens": "qa", "headline": "該当箇所が1件見つかりました。",
    "route": {"path": ["文書を検索"]}, "summary": {"total": 1},
    "scope": {"world": "w1", "scope_paths": [], "source": "all", "layer": "both",
             "depth_profile": "deep"},
    "duration_ms": 252000,
    "data": {"citations": [{"doc_id": DOC, "quote": "消費税率は10%", "span": [3, 3]}]},
    "sources": [{"doc_id": DOC, "download_url": "/documents/download?world=w1&rel=x"}],
}


@pytest.mark.parametrize("depth, label", [
    ("deep", "深く"),
    ("quick", "クイック"),
])
def test_inquiry_depth_profile_omitted_from_body_and_settings(page, web_base_url, depth, label):
    answer = {**_DEPTH_DEEP_ANSWER, "scope": {**_DEPTH_DEEP_ANSWER["scope"], "depth_profile": depth}}
    records = _open(page, web_base_url, settings=_CODEX_SETTINGS, stream_events=_answer_events(answer))
    _pick_all_scope(page)

    expect(page.locator("#depth-seg, #turn-reasoning")).to_have_count(0)
    _ask(page, "消費税率とは？")
    assert "depth_profile" not in records["turn_starts"][-1]
    expect(page.locator("#inquiry-sum")).not_to_contain_text(label)


def test_inquiry_old_depth_hidden_and_new_conversation_uses_default(page, web_base_url):
    _open(page, web_base_url, "/chat.html?conv=115", settings=_CODEX_SETTINGS)
    expect(page.locator("#messages")).to_contain_text("消費税率")
    expect(page.locator("#depth-seg, #tools-seg")).to_have_count(0)
    expect(page.locator("#inquiry-sum")).not_to_contain_text("深く")
    page.locator("#newbtn").click()
    expect(page.locator("#inquiry-sum")).to_contain_text("既定の設定")


_TOOLS_GRAPH_ONLY_ANSWER = {
    "lens": "qa", "headline": "原因候補は関係グラフから見つかりました。",
    "route": {"path": ["関係グラフを照会"]}, "summary": {"total": 1},
    "scope": {"world": "w1", "scope_paths": [], "source": "all", "layer": "both",
             "tools": {"grep": False, "fulltext": False, "graph": True}},
    "data": {"citations": [{"doc_id": DOC, "quote": "消費税率は10%", "span": [3, 3]}]},
    "sources": [{"doc_id": DOC, "download_url": "/documents/download?world=w1&rel=x"}],
}


def test_inquiry_graph_only_progress_without_manual_tools(page, web_base_url):
    records = _open(page, web_base_url, settings=_CODEX_SETTINGS, stream_events=[
        {"type": "node", "id": "tool-graph", "kind": "tool", "status": "done",
         "label": "関係グラフをたどる", "detail": "「TAX-RATE」の関連部品"},
        *_answer_events(_TOOLS_GRAPH_ONLY_ANSWER),
    ])
    _pick_all_scope(page)
    expect(page.locator("#tools-details-head")).to_have_count(0)
    _ask(page, "夜間バッチが異常終了しました。原因は？")
    assert "tools" not in records["turn_starts"][-1]
    expect(page.locator("#flow")).to_contain_text("関係グラフをたどる")
    expect(page.locator("#flow")).not_to_contain_text("資料を検索（語句そのまま）")
    expect(page.locator("#flow")).not_to_contain_text("資料を検索（全文/日本語）")


def test_inquiry_keyboard_selects_lens_without_tool_controls(page, web_base_url):
    _open(page, web_base_url, settings=_CODEX_SETTINGS)
    expect(page.locator("#tools-details-head, [data-tool]")).to_have_count(0)
    expect(page.locator("#lens-seg [data-lens='investigate']")).to_have_attribute("aria-pressed", "true")
    page.locator("#lens-seg [data-lens='author']").press("Enter")
    expect(page.locator("#lens-seg [data-lens='author']")).to_have_attribute("aria-pressed", "true")


def test_inquiry_tools_unavailable_graph_is_hidden_and_omitted_from_send(page, web_base_url):
    records = _open(page, web_base_url, settings=_CODEX_SETTINGS,
                    tools_availability={"grep": True, "fulltext": True, "graph": False})
    _pick_all_scope(page)
    expect(page.locator("#tools-seg")).to_have_count(0)
    _ask(page, "消費税率は？")
    expect(page.locator("#messages")).not_to_contain_text("現在利用できません")
    assert "tools" not in records["turn_starts"][-1]


_TOOLS_RETRY_HINT_ANSWER = {
    "lens": "qa", "headline": "該当する記述は見つかりませんでした（確証なし）。検索語を変えて試してください。",
    "route": {"path": ["文書を検索"]}, "summary": {"total": 0},
    "scope": {"world": "w1", "scope_paths": [], "source": "all", "layer": "both",
             "tools": {"grep": True, "fulltext": True, "graph": False}},
    "data": {"citations": []}, "sources": [],
    "retry_hints": [
        {"kind": "tools", "label": "OFF にした検索を戻す",
         "action": {"tools": {"grep": True, "fulltext": True, "graph": True}}},
    ],
}


def test_retry_hint_tools_button_resends_explicit_on_even_if_still_unavailable(page, web_base_url):
    records = _open(page, web_base_url, settings=_CODEX_SETTINGS,
                    tools_availability={"grep": True, "fulltext": True, "graph": False},
                    stream_events=_answer_events(_TOOLS_RETRY_HINT_ANSWER))
    _send(page, "消費税率とは？")
    expect(page.locator("#messages")).to_contain_text("OFF にした検索を戻す")

    page.locator(".retry-hint-btn", has_text="OFF にした検索を戻す").click()
    assert records["turn_starts"][-1].get("tools") == {"grep": True, "fulltext": True, "graph": True}
    expect(page.locator("#messages")).to_contain_text("現在利用できません")


def test_inquiry_omits_tools_despite_availability_drift(page, web_base_url):
    install_api_mocks(page, settings=_CODEX_SETTINGS,
                      tools_availability={"grep": True, "fulltext": True, "graph": True})
    turn_bodies = []

    def handle_turn_start(route):
        body = json.loads(route.request.post_data or "{}")
        turn_bodies.append(body)
        if (body.get("tools") or {}).get("graph") is True:
            _fulfill_json(route, {"detail": "検索経路 graph は現在利用できません"}, status=422)
            return
        _fulfill_json(route, {"turn_id": "turn-101", "conversation_id": 101})

    page.route("**/chat/turns", handle_turn_start)
    page.goto(f"{web_base_url}/chat.html")
    _pick_all_scope(page)
    expect(page.locator("#tools-seg")).to_have_count(0)
    _ask(page, "消費税率とは？")
    assert "tools" not in turn_bodies[-1]


def test_inquiry_does_not_restore_hidden_tools_from_history(page, web_base_url):
    records = _open(page, web_base_url, "/chat.html?conv=116", settings=_CODEX_SETTINGS)
    expect(page.locator("#messages")).to_contain_text("消費税率")
    expect(page.locator("#tools-seg")).to_have_count(0)
    _ask(page, "影響範囲を教えて")
    assert "tools" not in records["turn_starts"][-1]
    page.locator("#newbtn").click()
    expect(page.locator("#inquiry-sum")).not_to_contain_text("使う検索")


def test_new_conversation_during_pending_world_options_ignores_stale_conv_followup(page, web_base_url):
    held = {}
    records = install_api_mocks(page, settings=_CODEX_SETTINGS)
    page.route("**/world-options", lambda route: held.__setitem__("route", route))
    page.goto(f"{web_base_url}/chat.html?conv=116")
    expect(page.locator("#messages")).to_contain_text("消費税率")

    page.locator("#newbtn").click()
    expect(page.locator("#conv-title")).to_have_text("新しい会話")
    _fulfill_json(held["route"], {"worlds": ["w1"], "labels": {"w1": "4期"}})

    expect(page.locator("#scopelabel")).to_have_text("全体")
    expect(page.locator("#tools-details-head")).to_have_count(0)

    _ask(page, "消費税率とは")
    assert records["turn_starts"][-1]["scope_all"] is True
    assert "tools" not in records["turn_starts"][-1], "全軸未操作＝既定ONは body.tools キー自体を省略するはず"


def test_slash_prefix_message_sent_verbatim_without_body_lens(page, web_base_url):
    records = _open(page, web_base_url)
    _clear_all_scope(page)

    _ask(page, "/影響 消費税率を変えたい")
    body = records["turn_starts"][-1]
    assert body["message"] == "/影響 消費税率を変えたい"
    assert "lens" not in body
    expect(page.locator("#lens-seg [data-lens='investigate']")).to_have_class(ON)


_RETRY_HINT_ANSWER = {
    "lens": "qa", "headline": "該当する記述は見つかりませんでした（確証なし）。検索語を変えて試してください。",
    "route": {"path": ["文書を検索"]}, "summary": {"total": 0},
    "scope": {"world": "w1", "scope_paths": ["4期/02_設計"], "source": "explicit"},
    "data": {"citations": []}, "sources": [],
    "retry_hints": [
        {"kind": "scope", "label": "範囲を全体に広げる", "action": {"scope_all": True}},
    ],
}


def test_retry_hint_button_broadens_scope_and_resends(page, web_base_url):
    records = _open(page, web_base_url, stream_events=_answer_events(_RETRY_HINT_ANSWER))
    _send(page, "消費税率とは？")
    expect(page.locator("#messages")).to_contain_text("範囲を全体に広げる")

    page.locator("#input").fill("作成中の下書き")
    page.locator(".retry-hint-btn", has_text="範囲を全体に広げる").click()
    expect(page.locator("#input")).to_have_value("作成中の下書き")
    expect(page.locator("#rt")).to_contain_text("完了")
    body = records["turn_starts"][-1]
    assert body.get("scope_all") is True and "scope_paths" not in body
    assert body.get("message") == "消費税率とは？"


def _confirm_first_resend(page, base, question, text, settings=_CODEX_SETTINGS):
    """1回目の stream は確認カード（question）、2回目は回答。カードを選んで送信し、records を返す。"""
    calls = {"n": 0}

    def handle_turn_stream(route):
        calls["n"] += 1
        events = [question] if calls["n"] == 1 else _answer_events(IMPACT_ANSWER)
        route.fulfill(status=200, headers=SSE, body=_sse_body(events))

    records = install_api_mocks(page, settings=settings)
    page.route("**/chat/turns/*/stream?**", handle_turn_stream)
    page.goto(f"{base}/chat.html")
    _send(page, text)
    expect(page.locator(".askcard")).to_be_visible()
    page.locator("[data-qopt]").first.check()
    page.locator("[data-ask-submit]").click()
    expect(page.locator("#rt")).to_contain_text("完了")
    assert len(records["turn_starts"]) == 2
    return records


def _confirm_question(extra):
    return {
        "type": "question", "conversation_id": 101, "interaction_id": "confirm-abcd", "mode": "single",
        "prompt": "確認してから進めるよう指定されています。何を確認してから進めますか？",
        "options": [{"id": "scope", "label": "対象範囲（どの資料/システムか）",
                     "description": "どのフォルダ・資料・システムを対象にするか"}],
        "allow_free_text": True, "layer": None, "scope_paths": [], **extra,
    }


def test_confirm_first_resend_restores_slash_lens_via_question_payload(page, web_base_url):
    question = _confirm_question({"original_message": "税率表を確認してから進めて。", "lens": "impact",
                                  "lens_source": "slash", "lens_block": "qa"})
    records = _confirm_first_resend(page, web_base_url, question, "/影響 税率表を確認してから進めて。")
    resend = records["turn_starts"][1]
    assert resend.get("lens") == "investigate"
    assert resend.get("message", "").startswith("/影響 ")
    expect(page.locator("#lens-seg [data-lens='investigate']")).to_have_class(ON)


def test_confirm_first_resend_restores_tools_from_question_payload(page, web_base_url):
    question = _confirm_question({"original_message": "原因を確認してから進めて。", "lens": "qa",
                                  "lens_source": "explicit", "lens_block": None,
                                  "tools": {"grep": False, "fulltext": False, "graph": True}})
    records = _confirm_first_resend(page, web_base_url, question, "原因を確認してから進めて。")
    assert records["turn_starts"][1].get("tools") == {"grep": False, "fulltext": False, "graph": True}


_WEB_SEARCH_ELIGIBLE_SETTINGS = {
    **mock_api.SETTINGS_RESP,
    "agent": "codex", "codex_model_provider": "openai", "construct_id": "codex_openai",
    "web_search_available": True, "openai_endpoint_kind": "openai",
}


@pytest.mark.parametrize("override, visible", [
    (None, False),
    ({}, True),
    ({"openai_endpoint_kind": "azure"}, False),
    ({"codex_model_provider": "ollama", "construct_id": "codex_ollama"}, False),
    ({"web_search_available": False}, False),
])
def test_web_search_row_visibility(page, web_base_url, override, visible):
    settings = None if override is None else {**_WEB_SEARCH_ELIGIBLE_SETTINGS, **override}
    _open(page, web_base_url, settings=settings)
    _clear_all_scope(page)
    expect(page.locator("#websearchtoggle")).to_be_hidden()   # 共有資料の範囲が未選択のうちは出ない
    _pick_all_scope(page)
    if visible:
        expect(page.locator("#websearchtoggle")).to_be_visible()
    else:
        expect(page.locator("#websearchtoggle")).to_be_hidden()


def test_web_search_toggle_sends_body_web_search_true_only_when_on(page, web_base_url):
    records = _open(page, web_base_url, settings=_WEB_SEARCH_ELIGIBLE_SETTINGS)
    _pick_all_scope(page)
    expect(page.locator("#websearchtoggle")).to_be_visible()

    _ask(page, "消費税の最新情報は？")
    assert "web_search" not in records["turn_starts"][-1], "既定 OFF なのに web_search が送られている"

    page.locator("#inquiry-head").click()
    expect(page.locator("#websearchtoggle")).to_be_visible()
    page.locator("#websearchtoggle").click()
    expect(page.locator("#websearchtoggle")).to_have_class(ON)
    _ask(page, "もう一つ教えてください")
    assert records["turn_starts"][-1]["web_search"] is True


def test_web_search_restore_from_history_then_new_conversation_starts_off(page, web_base_url):
    _open(page, web_base_url, "/chat.html?conv=114", settings=_WEB_SEARCH_ELIGIBLE_SETTINGS)
    expect(page.locator("#messages")).to_contain_text("消費税")
    expect(page.locator("#websearchtoggle")).to_be_visible()
    expect(page.locator("#websearchtoggle")).to_have_class(ON)

    page.locator("#newbtn").click()
    expect(page.locator("#scopelabel")).to_have_text("全体")
    expect(page.locator("#websearchtoggle")).to_be_visible()
    expect(page.locator("#websearchtoggle")).not_to_have_class(ON)


def test_web_search_pending_conv_world_followup_restores_web_search(page, web_base_url):
    held = {}
    install_api_mocks(page, settings=_WEB_SEARCH_ELIGIBLE_SETTINGS)
    page.route("**/world-options", lambda route: held.__setitem__("route", route))
    page.goto(f"{web_base_url}/chat.html?conv=114")
    expect(page.locator("#messages")).to_contain_text("消費税")

    _fulfill_json(held["route"], {"worlds": ["w1"], "labels": {"w1": "4期"}})
    expect(page.locator("#websearchtoggle")).to_have_class(ON)


def test_inquiry_old_explicit_axis_does_not_affect_new_question(page, web_base_url):
    records = _open(page, web_base_url, "/chat.html?conv=118", settings=_CODEX_SETTINGS,
                    tools_availability={"grep": True, "fulltext": True, "graph": False})
    expect(page.locator("#messages")).to_contain_text("消費税率")

    _ask(page, "影響範囲を教えて")
    expect(page.locator("#messages")).not_to_contain_text("現在利用できません")
    body = records["turn_starts"][-1]
    assert "tools" not in body and "tools_explicit" not in body


def test_confirm_first_resend_does_not_persist_override_as_explicit(page, web_base_url):
    question = _confirm_question({"original_message": "原因を確認してから進めて。", "lens": "qa",
                                  "lens_source": "explicit", "lens_block": None,
                                  "tools": {"grep": True, "fulltext": True, "graph": True}})
    records = _confirm_first_resend(page, web_base_url, question, "原因を確認してから進めて。")
    resend = records["turn_starts"][1]
    assert resend.get("tools") == {"grep": True, "fulltext": True, "graph": True}
    assert "tools_explicit" not in resend, "チップを触っていないのに明示状態として保存してはいけない"
