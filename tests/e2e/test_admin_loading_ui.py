"""管理画面の読み込み待ちと画面切り替え。"""
from test_admin_console_ui import _install_console


def test_resource_wait_ends_on_error(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    page.clock.install()
    requests = []
    page.route("**/admin/ops/resources", lambda route: requests.append(route))
    page.goto(f"{web_base_url}/admin.html#resources")
    loading = page.locator("#screen .adm-loading")
    expect(loading).to_contain_text("使用量を計測")
    page.clock.fast_forward(5500)
    expect(loading).to_contain_text("時間がかかっています")
    requests[0].fulfill(status=503, json={"detail": "計測失敗"})
    expect(page.locator("#screen")).to_contain_text("計測失敗")
    expect(loading).to_have_count(0)


def test_switch_during_dashboard_load(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    requests = []
    page.route("**/admin/health", lambda route: requests.append(route))
    page.goto(f"{web_base_url}/admin.html")
    loading = page.locator("#screen .adm-loading")
    expect(loading).to_contain_text("ダッシュボード")
    page.locator('#sections a[href="#users"]').click()
    expect(page.frame_locator("#screen iframe").locator("#csv-open")).to_be_visible()
    requests[0].fulfill(json={"components": []})
    expect(loading).to_have_count(0)
    expect(page.locator("#screen-title")).to_have_text("ユーザー")
