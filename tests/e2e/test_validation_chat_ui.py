"""検証チャットは独立した質問を送る。"""
import pytest
from mock_api import install_api_mocks

expect = pytest.importorskip("playwright.sync_api").expect


def test_validation_chat_uses_standby(page, web_base_url):
    records = install_api_mocks(page)
    page.route("**/admin/publication/v1", lambda r: r.fulfill(json={
        "standby": {"id": "sample", "slot": "B", "model": "example"}}))
    page.goto(f"{web_base_url}/chat.html?candidate=sample&world=v1")
    expect(page.locator("#validation-title")).to_contain_text("データB")
    expect(page.locator("#sharebtn")).to_be_hidden()
    expect(page.locator("#convlist")).to_be_hidden()
    page.locator("#input").fill("test")
    page.locator("#send").click()
    expect(page.locator("#rt")).to_contain_text("完了")
    body = records["turn_starts"][-1]
    assert body["candidate"] == "sample" and body["scope_all"] is True
    assert "conversation_id" not in body and body["personal"] is False
    assert "conv=" not in page.url
