"""先に要求した会話・範囲が遅れて届いても、最後の選択を維持する。"""
import pytest
from _chat_page import _fulfill_json, _open, expect


def _hold(page, url, action):
    routes = []
    page.route(url, lambda route: routes.append(route))
    with page.expect_request(url):
        page.evaluate(action)
    page.wait_for_function("window.pending !== undefined")
    return routes[0]


@pytest.mark.parametrize("new_chat", [False, True])
def test_late_conversation(page, web_base_url, new_chat):
    _open(page, web_base_url)
    old = _hold(page, "**/conversations/901", "() => { window.pending = window.__sherpaChatTest.openConversation(901); }")
    if new_chat:
        page.locator("#newbtn").click()
    else:
        page.evaluate("window.__sherpaChatTest.openConversation(102)")
    title = page.locator("#conv-title").text_content()
    url = page.url
    _fulfill_json(old, {"conversation": {"id": 901, "title": "前の会話"}, "messages": []})
    page.evaluate("window.pending")
    expect(page.locator("#conv-title")).to_have_text(title)
    assert page.url == url
    assert page.evaluate("window.__sherpaChatTest.cid") == (None if new_chat else 102)


@pytest.mark.parametrize("status", [200, 503])
def test_late_scope(page, web_base_url, status):
    _open(page, web_base_url)
    expect(page.locator("#version")).to_have_value("w1")
    old = _hold(page, "**/scopes?world=w1", """async () => {
        const {loadScopes} = await import('./chat/scope.js');
        window.pending = loadScopes();
    }""")
    page.route("**/scopes?world=w2", lambda route: _fulfill_json(route, {
        "scopes": [{"path": "second", "label": "second"}]}))
    page.evaluate("""async () => {
        const select = document.getElementById('version');
        select.add(new Option('second', 'w2'));
        select.value = 'w2';
        await (await import('./chat/scope.js')).loadScopes();
    }""")
    panel = page.locator("#scopepanel")
    expect(panel.locator("[data-scope='second']")).to_have_count(1)
    _fulfill_json(old, {"scopes": [{"path": "first", "label": "first"}]}, status=status)
    page.evaluate("window.pending")
    expect(panel.locator("[data-scope='second']")).to_have_count(1)
