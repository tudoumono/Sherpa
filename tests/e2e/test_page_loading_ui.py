"""画面を開く通信、操作と定期更新の待ち表示を区別する。"""
from __future__ import annotations

import pytest
from mock_api import install_api_mocks


@pytest.mark.slow
def test_initial_and_submit_wait_without_tracking_background_poll(page, web_base_url):
    from playwright.sync_api import expect

    install_api_mocks(page)
    initial, post, health = [], [], []
    page.route("**/notifications", lambda route: initial.append(route))
    page.route("**/admin/announcements", lambda route: post.append(route))
    page.route("**/health/summary", lambda route: health.append(route))
    page.goto(f"{web_base_url}/home.html")
    badge = page.locator(".page-loading")
    expect(badge).to_be_visible()
    assert initial and health
    initial.pop().fulfill(json={"notifications": []})
    expect(badge).to_have_count(0)

    page.locator("#pf-open").click()
    page.locator("#pf-title").fill("表示しないタイトル")
    page.locator("#pf-body").fill("表示しない本文")
    page.locator("#pf-submit").click()
    expect(badge).to_have_text("処理しています…")
    assert badge.evaluate("el => getComputedStyle(el).pointerEvents") == "none"
    post.pop().abort()
    expect(page.locator("#pf-submit")).to_be_enabled()
    expect(badge).to_have_count(0)


@pytest.mark.slow
def test_navigation_and_return_clear_loading(page, web_base_url):
    from playwright.sync_api import expect

    install_api_mocks(page)
    destination = []
    page.route("**/workspace.html", lambda route: destination.append(route))
    page.goto(f"{web_base_url}/home.html")
    page.evaluate("""() => {
        new MutationObserver(() => {
            if (document.querySelector('.page-loading')?.textContent === '画面を開いています…')
                console.log('navigation-badge');
        }).observe(document.body, {childList:true, subtree:true});
    }""")
    with page.expect_console_message(lambda msg: msg.text == "navigation-badge"):
        page.locator('.nav a[href="workspace.html"]').click(no_wait_after=True)
    destination.pop().continue_()
    page.wait_for_url("**/workspace.html")
    page.go_back()
    expect(page.locator("#pf-open")).to_be_visible()
    expect(page.locator(".page-loading")).to_have_count(0)


@pytest.mark.slow
def test_overlapping_requests_keep_elapsed_time_and_clear_on_completion(page, web_base_url):
    from playwright.sync_api import expect

    install_api_mocks(page)
    page.goto(f"{web_base_url}/workspace.html")
    expect(page.locator("#file-count")).to_have_text("2 件")
    page.clock.install()
    page.evaluate("""() => {
      window.first = Sherpa.beginLoading('一覧を取得中');
      window.second = Sherpa.beginLoading('内容を確認中');
    }""")
    page.clock.fast_forward(3200)
    badge = page.locator(".page-loading")
    expect(badge).to_contain_text("内容を確認中")
    expect(badge).to_contain_text("経過 3秒")
    page.evaluate("second()")
    expect(badge).to_contain_text("一覧を取得中")
    page.evaluate("first()")
    expect(badge).to_have_count(0)
