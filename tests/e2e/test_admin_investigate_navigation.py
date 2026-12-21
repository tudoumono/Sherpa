"""運用アシスタントの応答待ちに管理メニューを移動する。"""
from __future__ import annotations

import pytest
from mock_api import install_api_mocks


@pytest.mark.slow
@pytest.mark.parametrize("outcome", ["success", "rejected", "retry_detail"])
def test_investigation_survives_menu_changes(page, web_base_url, outcome):
    from playwright.sync_api import expect

    install_api_mocks(page)
    target = {"kind": "ollama", "host": "test.example.invalid", "model": "local", "target": "one"}
    record = {"id": 42, "title": "稼働状況", "revision": 1, "target": "one",
              "turns": [{"role": "assistant", "text": "処理は完了しています。"}]}
    posts, reads = [], []

    def detail(route):
        reads.append(route.request.url)
        if outcome == "retry_detail" and len(reads) == 1:
            route.fulfill(status=503, json={"detail": "取得失敗"})
        else:
            route.fulfill(json=record)

    page.route("**/admin/answers?*", lambda r: r.fulfill(json={"items": [], "more": False}))
    page.route("**/admin/investigations?*", lambda r: r.fulfill(json={
        "items": [], "checks": [], "destination": target}))
    page.route("**/admin/investigations", lambda r: posts.append(r))
    page.route("**/admin/investigations/42", detail)
    page.goto(f"{web_base_url}/admin.html#investigate")
    question = page.get_by_label("調査内容")
    send = page.get_by_role("button", name="送信", exact=True)
    status = page.locator(".adm-thread [role=status]")
    answers = page.locator('#sections a[href="#answers"]')
    investigate = page.locator('#sections a[href="#investigate"]')
    expect(page.locator(".adm-discussion")).to_contain_text("何を調べますか")
    question.fill("処理の状況を教えて")
    spinner = status.locator(".spinner")
    send.click()
    expect(spinner).to_be_in_viewport()
    if outcome == "success":
        expect(status).to_contain_text("1秒経過")
    expect(status).to_contain_text("調査中")
    answers.click()
    expect(investigate).to_contain_text("調査中")
    expect(page.locator("#screen")).to_contain_text("該当する保存済み回答はありません。")
    investigate.click()
    expect(status).to_contain_text("調査中")
    expect(spinner).to_be_in_viewport()
    if outcome == "success":
        expect(status).not_to_contain_text("0秒経過")
    expect(question).to_be_disabled()
    expect(question).to_have_value("処理の状況を教えて")
    expect(send).to_be_disabled()

    answers.click()
    expect(page.locator("#screen-title")).to_have_text("回答履歴")
    if outcome == "rejected":
        posts[0].fulfill(status=409, json={"detail": "別の調査を実行中です。"})
    else:
        posts[0].fulfill(json={"id": 42})
        expect(investigate).to_contain_text("調査完了")
    investigate.click()
    if outcome == "rejected":
        expect(status).to_contain_text("別の調査を実行中です。")
        expect(question).to_have_value("処理の状況を教えて")
        expect(question).to_be_editable()
    else:
        if outcome == "retry_detail":
            retry = page.get_by_role("button", name="結果を再取得")
            expect(retry).to_be_visible()
            expect(spinner).to_have_count(0)
            expect(send).to_be_disabled()
            retry.click()
        expect(page.locator(".adm-discussion")).to_contain_text("処理は完了しています。")
        expect(question).to_have_value("")
    expect(spinner).to_have_count(0)
    expect(send).to_be_enabled()
    assert len(posts) == 1
