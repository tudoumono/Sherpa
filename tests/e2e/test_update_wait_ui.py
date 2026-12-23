"""更新待機中の質問の保護と管理画面での進行状況。"""
import pytest

from _chat_page import Q_IMPACT, SSE, _send, _sse_body, expect
from mock_api import install_api_mocks
from test_admin_console_ui import _install_console


def test_wait_preserves_stop_and_draft_until_resume(page, web_base_url):
    page.clock.install()
    install_api_mocks(page)
    state = {"waiting": False}
    pending = {}
    page.route("**/update-wait", lambda route: route.fulfill(json=state))
    page.route("**/chat/turns/*/stream?**", lambda route: pending.update(stream=route))

    def stop(route):
        pending["stream"].fulfill(status=200, headers=SSE, body=_sse_body([
            {"type": "stopped", "conversation_id": 101},
        ]))
        route.fulfill(json={"ok": True})

    page.route("**/chat/turns/*/stop", stop)
    page.goto(f"{web_base_url}/chat.html")
    with page.expect_request("**/chat/turns/*/stream?**"):
        _send(page, Q_IMPACT)
    draft = page.locator("#input")
    draft.fill("次の質問")
    state["scheduled_time"] = "09:30"
    page.clock.fast_forward(5000)
    expect(page.locator("#update-notice")).to_contain_text("09:30")
    expect(page.locator("#update-notice")).to_be_visible()
    expect(draft).to_be_editable()
    state["waiting"] = True
    page.clock.fast_forward(5000)
    expect(page.locator("#update-wait")).to_be_visible()
    expect(page.locator("#update-paused")).to_be_visible()
    expect(page.locator("#update-notice")).to_be_hidden()
    del state["scheduled_time"]
    send = page.locator("#send")
    expect(send).to_have_text("■")
    send.click()
    expect(page.locator(".stopped-note")).to_contain_text("停止しました")
    expect(send).to_be_disabled()
    draft.press("Enter")
    expect(draft).to_have_value("次の質問")
    state["waiting"] = False
    page.clock.fast_forward(5000)
    expect(send).to_be_enabled()
    expect(draft).to_be_editable()
    expect(draft).to_have_value("次の質問")


def test_wait_rejection_before_poll_restores_draft(page, web_base_url):
    install_api_mocks(page)
    page.route("**/update-wait", lambda route: route.fulfill(json={"waiting": False}))
    page.route("**/chat/turns", lambda route: route.fulfill(
        status=503, json={"detail": "更新待機中のため、新しい依頼の受付を停止しています。"}))
    page.goto(f"{web_base_url}/chat.html")
    _send(page, "  次の質問  ")
    expect(page.locator("#update-wait")).to_be_visible()
    expect(page.locator("#input")).to_have_value("  次の質問  ")


@pytest.mark.parametrize("auto, text", [
    (True, "取り込み 4 件（順番待ち 3 件を含む）は、次の起動後に続けます"),
    (False, "取り込み 3 件（順番待ち 3 件を含む）は、次の起動後に続けます。中断する取り込み 1 件は自動では再開しません"),
])
def test_jobs_only_displays_wait_counts(page, web_base_url, auto, text):
    _install_console(page)
    page.route("**/update-wait", lambda route: route.fulfill(json={
        "waiting": True, "chat": 2, "external": 0, "maintenance": 1, "ingest": 0, "resuming": 1, "queued": 3,
        "auto_resume": auto,
        "elapsed": 222, "action": "stop",
    }))
    page.goto(f"{web_base_url}/admin.html#jobs")
    banner = page.locator("#update-wait")
    expect(banner).to_contain_text("残り 3 件")
    expect(banner).to_contain_text("自動で停止")
    expect(banner).to_contain_text(text)
    expect(banner.locator("b")).to_have_text(["2 件", "0 件", "1 件", "0 件", "3 分 42 秒"])
    page.locator('#sections a[href="#dashboard"]').click()
    expect(banner).to_be_hidden()
