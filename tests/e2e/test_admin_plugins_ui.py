"""管理者向けのチャット拡張の照合。"""
import pytest
from test_admin_console_ui import _install_console


@pytest.mark.slow
def test_plugin_reload_separates_worker_and_web_and_disposes_prompt(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    prompt = '見本の指示</pre><img src=x onerror="alert(1)">'
    field = {"type": "string", "description": "解説"}
    schema = {"type": "object", "properties": {"explanation": field}, "required": ["explanation"]}
    plugins = [{"id": "example", "name": "出題", "action": "作成", "revision": "a" * 64,
                "worker_revision": "b" * 64, "prompt": prompt, "error": None,
                "outputs": [{"format": "json", "schema": schema, "instructions": "保存条件",
                             "full_prompt": prompt + "保存条件"}]},
               {"id": "broken", "name": "未設定", "action": "", "revision": None, "worker_revision": None,
                "error": "manifest.json を確認してください。", "outputs": [], "prompt": ""}]
    response = {"checked_at": "2026-01-01T00:00:00Z", "worker_status": "ok", "items": plugins}
    page.route("**/admin/chat-plugins/reload", lambda route: route.fulfill(json=response))
    page.goto(f"{web_base_url}/admin.html#chat-plugins")
    expect(page.locator("#sections a").last).to_have_text("チャットプラグイン")
    screen = page.locator("#screen")
    expect(screen).to_contain_text("版が異なります")
    expect(screen.locator("tr").filter(has_text="explanation")).to_contain_text("必須")
    screen.get_by_role("button", name="AI に渡す指示文").click()
    expect(screen).to_contain_text(prompt)
    expect(screen.locator("img")).to_have_count(0)
    schema["properties"]["question"] = {"type": "string"}
    schema["required"].append("question")
    plugins[0].update(enabled_revision="a" * 64, revision="c" * 64, worker_revision="c" * 64, prompt="新しい指示")
    reload = page.get_by_role("button", name="定義を再読み込み")
    reload.click()
    expect(screen).to_contain_text("同じ版")
    expect(screen).to_contain_text("有効化後に変更あり")
    expect(screen).to_contain_text("新しい指示")
    expect(screen).to_contain_text("新しい必須項目「question」")
    schema["properties"]["disabled"] = False
    plugins[0].update(worker_revision=None, worker_error="回答ワーカーで prompt.md を読み込めません。")
    reload.click()
    expect(screen).to_contain_text("回答側で読み込み失敗")
    expect(screen).to_contain_text("prompt.md")
    screen.get_by_role("button", name="JSON の出力定義").click()
    expect(screen.locator("details pre")).to_contain_text('"disabled": false')
    plugins[0].pop("worker_error")
    response["worker_status"] = "timeout"
    reload.click()
    expect(screen).to_contain_text("時間内に返事がありません")
    expect(screen).not_to_contain_text("同じ版")
    screen.get_by_role("button", name="未設定").click()
    expect(screen).to_contain_text("manifest.json")
    screen.get_by_role("button", name="出題").click()
    screen.get_by_role("button", name="AI に渡す指示文").click()
    expect(screen).to_contain_text("有効化後に変更あり")
    expect(screen).to_contain_text("新しい指示")
    page.locator('#sections a[href="#dashboard"]').click()
    expect(page.locator("#screen-title")).to_have_text("ダッシュボード")
    expect(page.locator("body")).not_to_contain_text("新しい指示")


@pytest.mark.slow
def test_plugin_activation_requires_matching_versions_and_reloads_after_switch(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    plugin = {"id": "brief", "name": "要約", "action": "まとめる", "enabled": False,
              "revision": "a" * 64, "worker_revision": "b" * 64, "outputs": [], "prompt": "要約する"}
    response = {"checked_at": "2026-01-01T00:00:00Z", "worker_status": "ok",
                "directory": "/tmp/example", "items": [plugin]}
    requests = []

    def toggle(route):
        payload = route.request.post_data_json
        requests.append(payload)
        if len(requests) == 1:
            route.fulfill(status=409, json={"detail": "定義を確認してください。"})
            return
        plugin.update(enabled=payload["enabled"], worker_revision=None)
        route.fulfill(json={"enabled": plugin["enabled"]})

    page.route("**/admin/chat-plugins/reload", lambda route: route.fulfill(json=response))
    page.route("**/admin/chat-plugins/toggle", toggle)
    page.goto(f"{web_base_url}/admin.html#chat-plugins")
    screen = page.locator("#screen")
    expect(screen).to_contain_text("/tmp/example")
    enable = screen.get_by_role("button", name="有効にする")
    expect(enable).to_be_disabled()
    plugin["worker_revision"] = plugin["revision"]
    page.get_by_role("button", name="定義を再読み込み").click()
    enable.click()
    expect(screen).to_contain_text("設定の変更を確認できません")
    enable.click()
    expect(screen).to_contain_text("回答側に未反映")
    screen.get_by_role("button", name="無効にする").click()
    expect(enable).to_be_disabled()
    assert requests == [{"id": "brief", "revision": "a" * 64, "enabled": value}
                        for value in (True, True, False)]
