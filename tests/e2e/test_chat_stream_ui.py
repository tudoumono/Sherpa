from __future__ import annotations

import re
import time

from _chat_page import Q_IMPACT, SSE, _answer_events, _fulfill_json, _send, _sse_body, expect
from mock_api import IMPACT_ANSWER, install_api_mocks

CONN_ERR = "接続エラー。もう一度お試しください。"


def _wait_until(predicate, timeout_ms=5000, interval_ms=20, page=None, message="条件が満たされなかった"):
    deadline = time.monotonic() + timeout_ms / 1000
    while not predicate():
        assert time.monotonic() < deadline, message
        page.wait_for_timeout(interval_ms)


def _settle(page):
    """保留 route の解放後、その Promise 継続が走り切るのを本物の fetch 往復で待つ。"""
    page.evaluate("async () => { try { await fetch('/chat/turns/running'); } catch (e) {} }")


def _wait_stream(page, pending, message="GET /chat/turns/*/stream が届かなかった"):
    _wait_until(lambda: "route" in pending, page=page, message=message)


def _wait_stops(page, stops, n, message="停止 POST が届かなかった"):
    _wait_until(lambda: len(stops) >= n, page=page, message=message)


def _hold_stop_flow(page, abort_on_stop=True):
    """stream GET と stop POST を保留する。abort_on_stop なら停止 POST 到着時に stream を切る（onerror 先着）。"""
    pending: dict = {}
    stops: list = []

    def on_stream(route):
        pending["route"] = route

    def on_stop(route):
        stops.append(route)
        stream_route = pending.pop("route", None) if abort_on_stop else None
        if stream_route is not None:
            stream_route.abort()

    page.route("**/chat/turns/*/stream?**", on_stream)
    page.route("**/chat/turns/*/stop", on_stop)
    return pending, stops


def test_chat_stop_button_stops_streaming_and_restores_ui(page, web_base_url):
    install_api_mocks(page)
    pending: dict = {}

    def handle_stop(route):
        stream_route = pending.pop("route", None)
        if stream_route is not None:
            stream_route.fulfill(status=200, headers=SSE, body=_sse_body([
                {"type": "node", "id": "understand", "kind": "think", "status": "active",
                 "label": "質問を理解", "detail": "確認しています"},
                {"type": "stopped", "conversation_id": 101},
            ]))
        _fulfill_json(route, {"ok": True})

    page.route("**/chat/turns/*/stream?**", lambda route: pending.__setitem__("route", route))
    page.route("**/chat/turns/*/stop", handle_stop)
    page.goto(f"{web_base_url}/chat.html")

    _send(page, Q_IMPACT)
    send_btn = page.locator("#send")
    expect(send_btn).to_have_class(re.compile(r"\bstopping\b"))
    expect(send_btn).to_have_text("■")

    send_btn.click()
    expect(page.locator(".stopped-note")).to_contain_text("停止しました")
    expect(send_btn).not_to_have_class(re.compile(r"\bstopping\b"))
    expect(send_btn).to_have_text("↑")
    expect(page.locator("#rt")).to_contain_text("停止しました")


def test_chat_enter_key_double_submit_during_pending_start_is_rejected(page, web_base_url):
    install_api_mocks(page)
    starts: list = []
    page.route("**/chat/turns", lambda route: starts.append(route))
    page.goto(f"{web_base_url}/chat.html")

    _send(page, Q_IMPACT, key="Enter")
    _wait_until(lambda: len(starts) >= 1, page=page, message="1回目の開始 POST が届かなかった")

    _send(page, "2回目の質問（届いてはいけない）", key="Enter")
    page.wait_for_timeout(150)
    assert len(starts) == 1, f"開始 POST が複数回飛んでいる（二重送信ガードが効いていない）: {len(starts)}"

    _fulfill_json(starts[0], {"turn_id": "turn-A", "conversation_id": 101})
    expect(page.locator("#rt")).to_contain_text("リアルタイム")


def test_chat_send_start_post_timeout_resets_sending_and_allows_resend(page, web_base_url):
    install_api_mocks(page)
    pending: dict = {}
    page.route("**/chat/turns", lambda route: pending.__setitem__("route", route))
    page.goto(f"{web_base_url}/chat.html")
    expect(page.locator("#turn-method option:checked")).to_have_count(1)
    page.clock.install()
    _send(page, Q_IMPACT, key="Enter")
    _wait_until(lambda: "route" in pending, page=page, message="開始 POST が届かなかった")

    page.clock.fast_forward(31000)
    expect(page.locator(".thinking")).to_contain_text("タイムアウト")
    expect(page.locator("#send")).to_be_enabled()

    pending.clear()
    _send(page, "再送の質問", key="Enter")
    _wait_until(lambda: "route" in pending, page=page,
                message="締切超過後の再送 POST が送れていない（S.sending が解除されていない）")


def test_chat_stale_start_post_completion_does_not_reset_sending_for_newer_generation(page, web_base_url):
    install_api_mocks(page)
    starts: list = []
    b_stream_hits: list = []

    def handle_b_stream(route):
        b_stream_hits.append(route.request)
        route.fallback()

    page.route("**/chat/turns", lambda route: starts.append(route))
    page.route("**/chat/turns/turn-B/stream?**", handle_b_stream)
    page.goto(f"{web_base_url}/chat.html")

    _send(page, "Aの質問", key="Enter")
    _wait_until(lambda: len(starts) >= 1, page=page, message="Aの開始POSTが届かなかった")

    page.locator("#newbtn").click()
    expect(page.locator("#messages")).to_contain_text("ようこそ")
    _send(page, "Bの質問", key="Enter")
    _wait_until(lambda: len(starts) >= 2, page=page,
                message="新しい画面からの開始 POST が送れていない（S.sending が解除されていない）")

    _fulfill_json(starts[0], {"turn_id": "turn-A", "conversation_id": 101})
    page.wait_for_timeout(150)

    _send(page, "Cの質問（届いてはいけない）", key="Enter")
    page.wait_for_timeout(150)
    assert len(starts) == 2, f"Bの応答待ち中にCが送信されている（S.sending が誤って解除された）: {len(starts)}"

    _fulfill_json(starts[1], {"turn_id": "turn-B", "conversation_id": 102})
    _wait_until(lambda: len(b_stream_hits) >= 1, page=page,
                message="Bのターン（turn-B）へ購読（GET stream）されていない＝孤児化している")


def test_chat_stop_before_first_response_shows_stopped_not_connection_error(page, web_base_url):
    install_api_mocks(page)
    pending: dict = {}
    held: dict = {}

    def handle_stop(route):
        held["stop_route"] = route
        stream_route = pending.pop("route", None)
        if stream_route is not None:
            stream_route.abort()

    page.route("**/chat/turns/*/stream?**", lambda route: pending.__setitem__("route", route))
    page.route("**/chat/turns/*/stop", handle_stop)
    page.goto(f"{web_base_url}/chat.html")
    send_btn = page.locator("#send")

    _send(page, Q_IMPACT)
    _wait_stream(page, pending)
    expect(send_btn).to_have_text("■")
    send_btn.click()

    expect(page.locator(".thinking")).to_contain_text("停止しました")
    _fulfill_json(held.pop("stop_route"), {"ok": True})
    _settle(page)

    expect(page.locator(".thinking")).to_contain_text("停止しました")
    expect(page.locator(".thinking")).not_to_contain_text("接続エラー")
    expect(page.locator("#rt")).to_contain_text("停止しました")
    expect(send_btn).to_have_text("↑")

    _send(page, "2件目の質問です。")
    _wait_stream(page, pending, "2件目の GET /chat/turns/*/stream が届かなかった")
    pending.pop("route").abort()

    thinking2 = page.locator(".thinking").last
    expect(thinking2).to_contain_text("接続エラー")
    expect(thinking2).not_to_contain_text("停止しました")
    expect(page.locator("#rt")).to_contain_text("待機中")
    expect(send_btn).to_have_text("↑")


def test_chat_stop_failure_after_new_chat_does_not_clobber_new_screen(page, web_base_url):
    install_api_mocks(page)
    pending, stops = _hold_stop_flow(page)
    page.goto(f"{web_base_url}/chat.html")

    _send(page, Q_IMPACT)
    _wait_stream(page, pending)
    page.locator("#send").click()
    _wait_stops(page, stops, 1)
    expect(page.locator(".thinking")).to_contain_text("停止しました")

    page.locator("#newbtn").click()
    expect(page.locator("#messages")).to_contain_text("ようこそ")
    expect(page.locator("#rt")).to_contain_text("待機中")

    _fulfill_json(stops[0], {"ok": False})
    _settle(page)

    expect(page.locator("#rt")).to_contain_text("待機中")
    expect(page.locator("#rt")).not_to_contain_text("接続エラー")
    expect(page.locator(".thinking")).to_have_count(0)


def test_chat_stop_correction_still_works_when_open_conversation_fetch_fails(page, web_base_url):
    install_api_mocks(page)
    pending, stops = _hold_stop_flow(page)
    page.route("**/conversations/999", lambda route: _fulfill_json(route, {"detail": "boom"}, status=500))
    page.goto(f"{web_base_url}/chat.html")

    _send(page, Q_IMPACT)
    _wait_stream(page, pending)
    page.locator("#send").click()
    _wait_stops(page, stops, 1)
    expect(page.locator(".thinking")).to_contain_text("停止しました")

    page.evaluate("(id) => window.__sherpaChatTest.openConversation(id).catch(() => {})", 999)
    expect(page.locator(".thinking")).to_contain_text("停止しました")

    _fulfill_json(stops[0], {"ok": False})
    _settle(page)

    expect(page.locator(".thinking")).to_contain_text(CONN_ERR)
    expect(page.locator("#rt")).to_contain_text(CONN_ERR)


def test_chat_stop_failure_after_next_turn_started_does_not_clobber_next_turn_ui(page, web_base_url):
    install_api_mocks(page)
    pending, stops = _hold_stop_flow(page)
    held: dict = {}
    starts_seen = {"n": 0}

    def handle_turn_start(route):
        starts_seen["n"] += 1
        if starts_seen["n"] == 1:
            route.fallback()
            return
        held["turn_start_route"] = route

    page.route("**/chat/turns", handle_turn_start)
    page.goto(f"{web_base_url}/chat.html")
    send_btn = page.locator("#send")

    _send(page, Q_IMPACT)
    _wait_stream(page, pending, "1件目の GET /chat/turns/*/stream が届かなかった")
    send_btn.click()
    expect(page.locator(".thinking")).to_contain_text("停止しました")
    expect(send_btn).to_have_text("↑")

    _send(page, "2件目の質問です。")
    _wait_until(lambda: "turn_start_route" in held, page=page, message="2件目の開始 POST が届かなかった")
    expect(send_btn).to_have_text("■")
    expect(page.locator("#messages")).to_have_attribute("aria-busy", "true")
    expect(page.locator("#rt")).to_contain_text("リアルタイム")
    thinking2 = page.locator(".thinking").last

    _fulfill_json(stops[0], {"ok": False})
    _settle(page)

    expect(send_btn).to_have_text("■")
    expect(page.locator("#messages")).to_have_attribute("aria-busy", "true")
    expect(page.locator("#rt")).to_contain_text("リアルタイム")
    expect(thinking2).not_to_contain_text("接続エラー")
    expect(thinking2).not_to_contain_text("停止しました")

    _fulfill_json(held.pop("turn_start_route"), {"turn_id": "turn-101", "conversation_id": 101})
    _wait_stream(page, pending, "2件目の GET /chat/turns/*/stream が届かなかった")
    pending.pop("route").abort()

    expect(thinking2).to_contain_text("接続エラー")
    expect(page.locator("#rt")).to_contain_text("待機中")
    expect(send_btn).to_have_text("↑")


def test_chat_stop_delayed_failure_from_older_turn_does_not_erase_newer_turns_pending_correction(
    page, web_base_url,
):
    install_api_mocks(page)
    pending, stops = _hold_stop_flow(page)
    page.goto(f"{web_base_url}/chat.html")
    send_btn = page.locator("#send")

    _send(page, "1件目の質問です。")
    _wait_stream(page, pending, "1件目の GET /chat/turns/*/stream が届かなかった")
    send_btn.click()
    _wait_stops(page, stops, 1, "1件目の停止 POST が届かなかった")
    expect(page.locator(".thinking")).to_contain_text("停止しました")
    expect(send_btn).to_have_text("↑")

    _send(page, "2件目の質問です。")
    _wait_stream(page, pending, "2件目の GET /chat/turns/*/stream が届かなかった")
    send_btn.click()
    _wait_stops(page, stops, 2, "2件目の停止 POST が届かなかった")
    thinking2 = page.locator(".thinking").last
    expect(thinking2).to_contain_text("停止しました")
    expect(page.locator("#rt")).to_contain_text("停止しました")

    _fulfill_json(stops[0], {"ok": False})
    _settle(page)
    expect(thinking2).to_contain_text("停止しました")
    expect(page.locator("#rt")).to_contain_text("停止しました")

    _fulfill_json(stops[1], {"ok": False})
    _settle(page)
    expect(thinking2).to_contain_text(CONN_ERR)
    expect(page.locator("#rt")).to_contain_text(CONN_ERR)


def test_chat_stop_failure_after_partial_answer_removed_thinking_still_corrects_rt(page, web_base_url):
    install_api_mocks(page)
    pending, stops = _hold_stop_flow(page, abort_on_stop=False)
    page.goto(f"{web_base_url}/chat.html")

    _send(page, Q_IMPACT)
    _wait_stream(page, pending)
    page.locator("#send").click()
    _wait_stops(page, stops, 1)

    pending.pop("route").fulfill(status=200, headers=SSE, body=_sse_body([{"type": "answer_delta", "text": "回答の一部です"}]))
    expect(page.locator(".thinking")).to_have_count(0)
    expect(page.locator("#rt")).to_contain_text("停止しました")

    _fulfill_json(stops[0], {"ok": False})
    _settle(page)
    expect(page.locator("#rt")).to_contain_text(CONN_ERR)
    expect(page.locator(".thinking")).to_have_count(0)


def test_chat_answer_delta_is_shown_at_once_not_typed_out(page, web_base_url):
    """answer_delta で届いた回答は数文字ずつ出さず、届いた時点で全文を一度に描く。"""
    install_api_mocks(page)
    pending, _stops = _hold_stop_flow(page, abort_on_stop=False)
    page.goto(f"{web_base_url}/chat.html")
    text = "消費税率の変更は計算プログラムと請求の締め処理に影響します。" * 6

    _send(page, Q_IMPACT)
    _wait_stream(page, pending)
    pending.pop("route").fulfill(status=200, headers=SSE, body=_sse_body([{"type": "answer_delta", "text": text}]))

    expect(page.locator("#messages .headline").last).to_have_text(text, timeout=200)


def test_chat_stop_failure_after_answer_already_landed_is_ignored(page, web_base_url):
    install_api_mocks(page)
    pending, stops = _hold_stop_flow(page, abort_on_stop=False)
    page.goto(f"{web_base_url}/chat.html")
    send_btn = page.locator("#send")

    _send(page, Q_IMPACT)
    _wait_stream(page, pending)
    send_btn.click()
    _wait_stops(page, stops, 1)

    pending.pop("route").fulfill(status=200, headers=SSE, body=_sse_body(_answer_events(IMPACT_ANSWER)))
    expect(page.locator("#rt")).to_contain_text("完了")
    expect(send_btn).to_have_text("↑")

    _fulfill_json(stops[0], {"ok": False})
    _settle(page)
    expect(page.locator("#rt")).to_contain_text("完了")
    expect(page.locator("#rt")).not_to_contain_text("待機中")
    expect(page.locator("#rt")).not_to_contain_text("接続エラー")
