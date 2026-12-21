from _chat_page import _ask, _clear_all_scope, _open_conv, _pick_all_scope, expect
from mock_api import install_api_mocks

_ITEM = {
    "id": "digest", "name": "要約", "base": "investigate", "revision": "a" * 64,
    "action": "要約する", "message": "資料の要点をまとめてください",
    "fields": [{"id": "length", "label": "長さ", "options": ["短く", "詳しく"]},
               {"id": "topic", "label": "テーマ", "options": []}],
}


def _open_extensions(page, base):
    records = install_api_mocks(page)
    page.route("**/chat/extensions", lambda r: r.fulfill(json=[_ITEM]))
    page.goto(f"{base}/chat.html")
    page.locator('[data-extension="digest"]').click()
    return records["turn_starts"]


def test_extension_action_and_followup_use_selected_fields(page, web_base_url):
    turns = _open_extensions(page, web_base_url)
    _pick_all_scope(page)
    page.locator("#extension-panel select").select_option("詳しく")
    page.locator("#extension-panel input").fill("操作")
    page.get_by_role("button", name="要約する", exact=True).click()
    expect(page.locator("#rt")).to_contain_text("完了")
    assert turns[0]["message"] == _ITEM["message"]
    assert turns[0]["scope_all"] and turns[0]["lens"] == "investigate"
    assert turns[0]["extension"] == {
        "id": "digest", "revision": _ITEM["revision"], "values": {"length": "詳しく", "topic": "操作"}}
    _ask(page, "注意点も教えて")
    assert turns[1]["extension"] == turns[0]["extension"]
    assert turns[1]["conversation_id"] and turns[1]["message"] == "注意点も教えて"
    page.locator("#inquiry-head").click()
    page.locator('[data-lens="investigate"]').click()
    expect(page.locator("#extension-panel")).to_be_hidden()
    _ask(page, "通常の質問")
    assert "extension" not in turns[2]


def test_extension_requires_shared_scope_and_resets_on_conversation_change(page, web_base_url):
    turns = _open_extensions(page, web_base_url)
    _clear_all_scope(page)
    page.locator("#extension-panel button").click()
    expect(page.locator("#toast")).to_contain_text("共有資料を選んでください")
    _pick_all_scope(page)
    page.locator("#personaltoggle").click()
    page.locator("#extension-panel button").click()
    expect(page.locator("#toast")).to_contain_text("個人ファイルをオフ")
    assert not turns
    _open_conv(page, 101)
    expect(page.locator("#extension-panel")).to_be_hidden()
    expect(page.locator('[data-extension="digest"]')).to_have_attribute("aria-pressed", "false")


def test_extension_question_cannot_be_forwarded_after_switch(page, web_base_url):
    from _chat_page import SSE, _sse_body

    question = {"type": "question", "conversation_id": 101, "interaction_id": "confirm-1",
                "extension_only": True, "prompt": "対象は？", "options": [{"label": "概要"}]}
    turns = _open_extensions(page, web_base_url)
    page.route("**/chat/turns/*/stream?**", lambda r: r.fulfill(headers=SSE, body=_sse_body([question])))
    _pick_all_scope(page)
    page.locator("#extension-panel button").click()
    expect(page.locator("#rt")).to_contain_text("確認待ち")
    page.locator("#inquiry-head").click()
    page.locator('[data-lens="investigate"]').click()
    expect(page.locator(".askactions")).to_contain_text("質問欄から補足")
    expect(page.locator("[data-ask-submit]")).to_have_count(0)
    page.route("**/conversations/102", lambda r: r.fulfill(json={
        "conversation": {"id": 102, "title": "前の会話"}, "messages": [
            {"role": "user", "content": "要約"},
            {"role": "assistant", "answer": {"lens": "clarify", "question": question}}]}))
    _open_conv(page, 102)
    expect(page.locator(".bubble-user")).to_have_text("要約")
    expect(page.locator(".askactions")).to_contain_text("質問欄から補足")
    expect(page.locator("[data-ask-submit]")).to_have_count(0)
    assert len(turns) == 1


def test_output_choice_is_sent_separately_from_fields(page, web_base_url):
    records = install_api_mocks(page)
    item = {**_ITEM, "base": "author", "outputs": ["json", "csv", "md"]}
    page.route("**/chat/extensions", lambda r: r.fulfill(json=[item]))
    page.goto(f"{web_base_url}/chat.html")
    page.locator('[data-extension="digest"]').click()
    _pick_all_scope(page)
    output = page.get_by_role("combobox", name="出力形式", exact=True)
    expect(output).to_have_value("json")
    output.select_option("csv")
    page.locator("#extension-panel button").click()
    expect(page.locator("#rt")).to_contain_text("完了")
    turn, = records["turn_starts"]
    assert turn["lens"] == "author" and turn["extension"]["output"] == "csv"
    assert turn["extension"]["values"] == {"length": "短く", "topic": ""}
