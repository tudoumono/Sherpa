"""管理画面の公開操作。サーバーの確認値をそのまま渡し、公開先と待機側を混同しない。"""
from playwright.sync_api import expect

from mock_api import install_api_mocks


def _setup(page, **updates):
    install_api_mocks(page)
    shared = dict(provider="Ollama", model="sample", dimensions=1024, documents=14, errors=0, missing=0,
                  bytes=2000, cache_bytes=300, status="ready")
    state = dict(world="w1", live=dict(shared, slot="A", id="one"),
                 standby=dict(shared, slot="B", id="two"), mode="important",
                 free_bytes=8000, required_bytes=6000, shared_bytes=200, changes={},
                 blocked=[], busy=False, token="confirmation")
    state.update(updates)
    sent = []

    def handle(route):
        if route.request.method == "POST":
            req = route.request.post_data_json
            sent.append(req)
            if req["action"] == "search":
                route.fulfill(json=dict(results=[dict(path=req["slot"] + ".txt", text="<i>比較</i>")], elapsed_ms=2))
                return
            if req["action"] == "switch":
                state["live"], state["standby"] = state["standby"], state["live"]
            if req["action"] == "mode":
                state["mode"] = req["mode"]
        route.fulfill(json=state)

    page.route("**/admin/publication/w1", handle)
    return sent


def _folders(page, web_base_url):
    page.goto(web_base_url + "/ingest.html?embed=1&section=folders")
    page.locator("#tabbtn-publication").click()
    expect(page.locator("#tab-publication table")).to_be_visible()


def test_compare_then_switch(page, web_base_url):
    sent = _setup(page)
    _folders(page, web_base_url)
    page.get_by_label("検索語", exact=True).fill("比較")
    page.get_by_role("button", name="公開中と比較").click()
    expect(page.locator(".pub-hit")).to_have_count(2)
    expect(page.locator(".pub-hit i")).to_have_count(0)
    assert [r["slot"] for r in sent] == ["A", "B"]
    expect(page.locator('a[href*="candidate=two"]')).to_be_visible()
    page.once("dialog", lambda d: d.dismiss())
    page.locator('[data-pub="switch"]').click()
    assert len(sent) == 2
    page.once("dialog", lambda d: d.accept())
    page.locator('[data-pub="switch"]').click()
    expect(page.locator('a[href*="candidate=one"]')).to_be_visible()
    assert sent[-1] == {"action": "switch", "token": "confirmation"}


def test_no_switch_before_refresh_and_no_build_without_space(page, web_base_url):
    _setup(page, free_bytes=1, changes={"modified": ["file"]})
    _folders(page, web_base_url)
    expect(page.locator('[data-pub="switch"]')).to_be_disabled()
    expect(page.locator('[data-pub="build"]')).to_be_disabled()
    expect(page.locator('[data-pub="delete"]')).to_have_count(1)
    expect(page.locator('[data-pub="refresh"]')).to_be_disabled()


def test_refresh_does_not_switch(page, web_base_url):
    sent = _setup(page, changes={"modified": ["file"]})
    _folders(page, web_base_url)
    expect(page.locator('[data-pub="switch"]')).to_be_disabled()
    page.once("dialog", lambda d: d.accept())
    page.locator('[data-pub="refresh"]').click()
    expect(page.locator("#tab-publication")).to_contain_text("操作を受け付けました")
    assert sent == [{"action": "refresh", "token": "confirmation"}]


def test_standby_replacement_requires_confirmation(page, web_base_url):
    sent = _setup(page)
    _folders(page, web_base_url)
    prompts = []
    page.on("dialog", lambda d: (prompts.append(d.message), d.accept()))
    page.locator('[data-pub="build"]').click()
    expect(page.locator("#tab-publication")).to_contain_text("操作を受け付けました")
    assert "上書き" in prompts[0]
    assert sent == [{"action": "build", "token": "confirmation", "overwrite": True}]


def test_mode_is_saved_in_ingest_settings(page, web_base_url):
    sent = _setup(page)
    page.goto(web_base_url + "/admin-settings.html?embed=1&section=ingest-settings#ingest")
    page.locator("#publication-mode select").select_option("manual")
    page.once("dialog", lambda d: d.accept())
    page.locator('[data-pub="mode"]').click()
    expect(page.locator("#publication-mode")).to_contain_text("公開方法を保存しました")
    assert sent == [{"action": "mode", "mode": "manual", "token": "confirmation"}]


def test_recheck_originals_without_starting_ingest(page, web_base_url):
    other = _setup(page)
    calls = []
    data = dict(status="idle", message="", token="first", slot="A", root_path="/sample", rule_count=1)

    def recheck(route):
        if route.request.method == "POST":
            calls.append(route.request.post_data_json)
            data.update(status="completed", verified=True, files=3, message="同じ資料を取得しました。")
            route.fulfill(status=202, json={**data, "status": "queued", "verified": False})
        else:
            route.fulfill(json=data)

    page.route("**/worlds/w1/source-recheck", recheck)
    page.route("**/worlds/w1/graph-rebuild", lambda r: r.fulfill(json={"status": "idle"}))
    page.goto(web_base_url + "/ingest.html?embed=1&section=folders")
    button = page.get_by_role("button", name="復元した原本を再照合")
    expect(button).to_be_enabled()
    page.once("dialog", lambda d: d.dismiss())
    button.click()
    expect(button).to_be_enabled()
    assert not calls
    data.update(token="latest")
    page.once("dialog", lambda d: d.accept())
    button.click()
    out = page.locator("[data-recheck-status]")
    expect(out).to_contain_text("原本の再照合（完了）・MCP全文検索（完了）", timeout=8000)
    assert calls == [{"token": "latest"}] and not other
