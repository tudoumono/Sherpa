"""会話と回答の書き出し、調べ方の履歴と出典のページ送り。"""
from _chat_page import _clear_all_scope
from mock_api import install_api_mocks
from playwright.sync_api import expect


def _open(page, base):
    install_api_mocks(page)
    messages = []
    for i, count in enumerate((0, 1, 100)):
        qid = i * 2 + 1
        rows = [{"path": "階層/" * 16 + "資料" * 40 + str(j) + ".pdf", "group": "回答の根拠",
                 "positions": [f"{j + 1}ページ"], "reason": ""} for j in range(count)]
        messages.extend([{"id": qid, "role": "user", "content": f"質問{i}"},
                         {"id": qid + 1, "role": "assistant", "answer": {
                             "user_message_id": qid, "headline": f"回答{i}", "lens": "investigate",
                             "method": {"label": "以前の名称", "model": "model-old", "provider": "ollama"},
                             "sources": [], "source_rows": rows}}])
    conv = {"conversation": {"id": 777, "title": "架空の確認", "origin": "own", "version": "v1"},
            "messages": messages}
    page.route("**/conversations/777", lambda route: route.fulfill(json=conv))
    page.goto(base + "/chat.html")
    page.evaluate("window.__sherpaChatTest.openConversation(777)")
    expect(page.locator("#messages [data-export]")).to_have_count(3)


def test_long_sources_and_page_controls(page, web_base_url):
    _open(page, web_base_url)
    groups = page.locator(".ref-list")
    expect(groups.first.locator(".ref-none")).to_have_count(4)
    expect(groups.nth(1).locator(".ref-entry")).to_have_count(1)
    last = groups.last
    expect(last.locator(".ref-entry:visible")).to_have_count(3)
    help_button = last.locator(".ref-help").first
    help_button.scroll_into_view_if_needed()
    expect(help_button).to_be_in_viewport(ratio=1)
    help_button.click()
    expect(last.locator(".ref-explain:popover-open")).to_have_count(1)
    page.keyboard.press("Escape")
    last.locator("[data-expand-sources]").click()
    expect(last.locator(".ref-entry:visible")).to_have_count(10)
    for _ in range(9):
        last.locator('[data-page="1"]').click()
    expect(last.locator(".ref-entry:visible").last).to_contain_text("100ページ")
    expect(last.locator('[data-page="1"]')).to_be_disabled()
    for width in (1360, 810, 390):
        page.set_viewport_size({"width": width, "height": 860})
        page.wait_for_function("() => {const el=document.getElementById('messages');return el.scrollWidth <= el.clientWidth + 1}", timeout=2000)


def test_pair_filename_and_backdrop(page, web_base_url, tmp_path):
    _open(page, web_base_url)
    expect(page.locator("#messages")).to_contain_text("以前の名称")
    page.locator("[data-export]").nth(1).click()
    dialog = page.locator(".save-chat")
    title = dialog.locator("h2").bounding_box()
    page.mouse.move(title["x"] + 6, title["y"] + 6)
    page.mouse.down()
    page.mouse.move(5, 5, steps=4)
    page.mouse.up()
    expect(dialog).to_be_visible()
    page.mouse.click(5, 5)
    expect(dialog).to_be_hidden()
    page.locator("[data-export]").nth(1).click()
    dialog.locator("input").fill("個別確認")
    with page.expect_download() as info:
        dialog.locator(".btn-primary").click()
    assert info.value.suggested_filename == "個別確認.md"
    info.value.save_as(tmp_path / "pair.md")
    body = (tmp_path / "pair.md").read_text()
    assert "質問1" in body and "回答1" in body and "model-old" in body
    assert "質問0" not in body and "回答2" not in body


def test_third_generated_action_and_method_sent_independently(page, web_base_url, monkeypatch):
    from dataclasses import replace
    from scripts.dev import gen_answer_kinds_web as gen
    from sherpa import answer_kinds as kinds

    extra = replace(kinds.kind("author"), name="sample_task", label="追加の作成", answer_label="追加の作成")
    monkeypatch.setattr(kinds, "KINDS", (*kinds.KINDS, extra))
    install_api_mocks(page)
    page.route("**/answer-kinds.js", lambda r: r.fulfill(content_type="text/javascript", body=gen.render_js()))
    page.route("**/chat.html", lambda r: r.fulfill(content_type="text/html; charset=utf-8",
               body=gen.render_html(gen.HTML_PATH.read_text())))
    page.route("**/chat/methods", lambda r: r.fulfill(json=[
        {"id":"d"*64, "default":True, "label":"カスタム", "provider":"ollama", "model":"sample"}]))
    page.goto(web_base_url + "/chat.html")
    expect(page.locator("#scopelabel")).to_have_text("全体")
    page.get_by_role("button", name="追加の作成").click()
    expect(page.locator("#lens-seg [data-lens]")).to_have_count(3)
    expect(page.locator("#turn-method")).to_have_value("d"*64)
    page.locator("#input").fill("成果物を作成してください")
    with page.expect_request("**/chat/turns", timeout=3000) as request:
        page.locator("#send").click()
    body = request.value.post_data_json
    assert body["lens"] == "sample_task" and body["method_id"] == "d"*64 and body["scope_all"]


def test_create_only_from_personal_files(page, web_base_url):
    install_api_mocks(page)
    page.goto(web_base_url + "/chat.html")
    _clear_all_scope(page)
    page.locator("#personaltoggle").click()
    page.locator("[data-lens=author]").click()
    expect(page.locator("#scope-note")).to_contain_text("自分のワークスペース")
    expect(page.locator("#websearchtoggle")).to_be_hidden()
    page.locator("#input").fill("個人資料で作成")
    with page.expect_request("**/chat/turns", timeout=3000) as request:
        page.locator("#send").click()
    body = request.value.post_data_json
    assert body["personal"] and body["lens"] == "author"
    assert not any(body.get(k) for k in ("scope_all", "scope_paths", "web_search"))


def test_method_default_and_change_clear_unavailable_web_search(page, web_base_url):
    records = install_api_mocks(page)
    page.route("**/chat/methods", lambda route: route.fulfill(json=[
        {"id": "a"*64, "label": "短い確認", "model": "a", "provider": "ollama", "web_search": False},
        {"id": "b"*64, "label": "仕様確認", "model": "b", "provider": "openai", "web_search": True, "default": True},
    ]))
    page.goto(f"{web_base_url}/chat.html")
    picker = page.get_by_role("combobox", name="調べ方")
    expect(picker).to_have_value("b"*64, timeout=1500)
    expect(picker.locator("option")).to_have_text(["短い確認", "仕様確認"])
    expect(page.locator("#scopelabel")).to_have_text("全体")
    page.locator("#websearchtoggle").click()
    picker.select_option(label="短い確認")
    expect(page.locator("#websearchtoggle")).to_be_hidden()
    page.locator("#input").fill("確認してください")
    page.locator("#send").click()
    expect(page.locator("#rt")).to_contain_text("完了")
    body = records["turn_starts"][-1]
    assert body["method_id"] == "a"*64 and "web_search" not in body


def test_method_load_error_blocks_send_until_retry(page, web_base_url):
    records = install_api_mocks(page)
    page.route("**/chat/methods", lambda route: route.fulfill(status=503, json={}), times=1)
    page.goto(f"{web_base_url}/chat.html")
    expect(page.locator("#method-reload")).to_be_visible()
    page.locator("#input").fill("質問")
    page.locator("#send").click()
    expect(page.locator("#input")).to_have_value("質問")
    assert not records["turn_starts"]
    page.locator("#method-reload").click()
    expect(page.locator("#turn-method option:checked")).to_have_text("既定の設定")
    page.locator("#input").fill("再試行")
    page.locator("#send").click()
    expect(page.locator("#rt")).to_contain_text("完了")
    assert "method_id" not in records["turn_starts"][-1]


def test_method_dropdown_retains_selection_across_reorder_and_requires_reselection(page, web_base_url):
    records = install_api_mocks(page)
    rows = [{"id": str(i).zfill(64), "label": f"調査{i}", "model": "demo", "provider": "ollama",
             "default": i == 2, "description": f"説明{i}"} for i in range(20)]
    page.route("**/chat/methods", lambda route: route.fulfill(json=rows))
    page.goto(f"{web_base_url}/chat.html")
    picker = page.get_by_role("combobox", name="調べ方")
    expect(picker).to_have_value(rows[2]["id"])
    picker.select_option(label="調査18")
    expect(page.locator("#method-description")).to_have_text("説明18")
    rows.reverse()
    page.locator("#method-reload").click()
    expect(picker.locator("option").first).to_have_text("調査19")
    expect(picker).to_have_value(rows[1]["id"])
    rows.pop(1)
    page.locator("#method-reload").click()
    expect(page.locator("#method-description")).to_contain_text("選び直してください")
    expect(picker.locator("option:checked")).to_have_count(0)
    page.locator("#input").fill("調査してください")
    page.locator("#send").click()
    assert not records["turn_starts"]
    picker.select_option(label="調査2")
    expect(page.locator("#method-description")).to_have_text("説明2")
