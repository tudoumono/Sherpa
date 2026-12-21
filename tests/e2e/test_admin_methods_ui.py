"""割り当て済みの調べ方の編集・解除・削除。"""
from __future__ import annotations

import pytest
from mock_api import install_api_mocks

_LOCAL = "http://localhost:11434"
_MODEL = {"name": "sample", "label": "標準", "description": "元の説明", "audience": "all", "external": True,
          "chat": True, "embed": True, "image": True}


def _open_methods(page, web_base_url, **overrides):
    install_api_mocks(page)
    config = {
        "revision": "test", "suggest_standard": True, "indices": [], "uses": [], "image": {"ollama": True},
        "connections": {_LOCAL: {"name": "ローカル", "models": [_MODEL]}},
        "templates": [{"label": "別の候補", "description": ""}], **overrides,
    }
    writes = []

    def respond(route):
        if route.request.method == "PUT":
            writes.append(route.request.post_data_json)
            if "method_order" in writes[-1]:
                config["method_order"] = writes[-1]["method_order"]
            else:
                config.update(writes[-1])
            return route.fulfill(json={"ok": True})
        route.fulfill(json=config)

    page.route("**/admin/ai", respond)
    page.goto(f"{web_base_url}/admin.html#model-settings")
    return writes


@pytest.mark.slow
def test_edit_published_method_does_not_accept_suggested_default(page, web_base_url):
    from playwright.sync_api import expect

    writes = _open_methods(page, web_base_url)
    expect(page.get_by_role("radio", name="標準 を既定にする")).to_be_checked()
    edit = page.get_by_role("button", name="標準 を編集")
    edit.click()
    dialog = page.get_by_role("dialog")
    save = dialog.get_by_role("button", name="保存", exact=True)
    dialog.get_by_label("利用者向けの説明").fill("新しい説明")
    save.click()
    expect(page.locator(".ai-matrix")).to_contain_text("新しい説明")
    assert writes[0]["connections"][_LOCAL]["models"] == [{**_MODEL, "description": "新しい説明"}]

    edit.click()
    dialog.get_by_label("表示名").fill("通常")
    messages = []
    page.once("dialog", lambda d: (messages.append(d.message), d.dismiss()))
    save.click()
    assert len(writes) == 1 and "外部利用を解除" in messages[0]
    page.once("dialog", lambda d: d.accept())
    save.click()
    expect(page.get_by_role("button", name="通常 を編集")).to_be_visible()
    assert writes[1]["connections"][_LOCAL]["models"] == [
        {**_MODEL, "description": "新しい説明", "label": "通常", "external": False}]
    assert all("chat_default" not in w and "templates" not in w for w in writes)


@pytest.mark.slow
@pytest.mark.parametrize("action", ["割り当てを解除", "調べ方を削除"])
def test_remove_public_method_preserves_registered_model(page, web_base_url, action):
    from playwright.sync_api import expect

    writes = _open_methods(page, web_base_url)
    page.get_by_role("button", name="標準 を編集").click()
    button = page.get_by_role("dialog").get_by_role("button", name=action)
    messages = []
    page.once("dialog", lambda d: (messages.append(d.message), d.dismiss()))
    button.click()
    assert not writes and "外部アプリ" in messages[0]
    page.once("dialog", lambda d: d.accept())
    button.click()
    expect(page.get_by_role("button", name="別の候補 のAIを割り当て")).to_be_enabled()
    assert len(writes) == 1 and "chat_default" not in writes[0]
    assert writes[0]["connections"][_LOCAL]["models"] == [
        {**_MODEL, "label": "", "description": "", "audience": "", "external": False}]
    if action == "調べ方を削除":
        assert "templates" not in writes[0]
        expect(page.get_by_role("button", name="標準 を編集")).to_have_count(0)
    else:
        assert writes[0]["templates"] == [{"label": "別の候補", "description": ""},
                                          {"label": "標準", "description": "元の説明"}]
        page.once("dialog", lambda d: d.accept())
        page.get_by_role("button", name="標準 を削除").click()
        expect(page.get_by_role("button", name="標準 を編集")).to_have_count(0)
        assert writes[1]["templates"] == [{"label": "別の候補", "description": ""}]


@pytest.mark.parametrize(("key", "hint"), [("chat_default", "チャットの既定"), ("ops_model", "運用アシスタント")])
def test_method_in_use_allows_edit_only(page, web_base_url, key, hint):
    from playwright.sync_api import expect

    _open_methods(page, web_base_url, **{key: [_LOCAL, "sample"]})
    page.get_by_role("button", name="標準 を編集").click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text(hint)
    expect(dialog.get_by_role("button", name="保存")).to_be_enabled()
    for action in ["割り当てを解除", "調べ方を削除"]:
        expect(dialog.get_by_role("button", name=action)).to_have_count(0)


def test_edit_waits_for_unsaved_default(page, web_base_url):
    from playwright.sync_api import expect

    other = {**_MODEL, "name": "other", "label": "別の方法"}
    writes = _open_methods(page, web_base_url, chat_default=[_LOCAL, "sample"],
                           connections={_LOCAL: {"name": "ローカル", "models": [_MODEL, other]}})
    selected = page.get_by_role("radio", name="別の方法 を既定にする")
    selected.click()
    edit = page.get_by_role("button", name="標準 を編集")
    edit.click()
    expect(page.locator(".admin-ai")).to_contain_text("取り消してから編集してください")
    expect(selected).to_be_checked()
    expect(page.get_by_role("dialog")).to_have_count(0)
    page.get_by_role("button", name="取り消す").click()
    edit.click()
    expect(page.get_by_role("dialog")).to_be_visible()
    assert not writes


def test_embedding_only_model_has_no_method_and_keeps_unassigned_template(page, web_base_url):
    from playwright.sync_api import expect

    writes = _open_methods(page, web_base_url, suggest_standard=False)
    page.locator('#sections a[href="#profiles"]').click()
    form = page.locator('form[data-model="sample"]')
    expect(form.locator(".ai-method")).to_be_visible()
    form.get_by_label("チャット", exact=True).uncheck()
    expect(form.locator(".ai-method")).to_be_hidden()
    expect(form.get_by_label("画像送信")).to_be_disabled()
    page.once("dialog", lambda d: d.accept())
    form.get_by_role("button", name="保存", exact=True).click()
    expect(form.locator("input[name=chat]")).not_to_be_checked()
    expect(page.locator(".admin-ai > [role=status]")).to_have_text("保存しました。")
    expect(form.locator(".ai-method")).to_be_hidden()
    item = writes[-1]["connections"][_LOCAL]["models"][0]
    assert item["embed"] and not any(item[k] for k in ("chat", "image", "external", "audience", "label", "description"))
    assert writes[-1]["templates"][-1] == {"label": "標準", "description": "元の説明"}
    form.get_by_label("チャット", exact=True).check()
    expect(form.locator(".ai-method")).to_be_visible()


@pytest.mark.slow
def test_profiles_share_pending_methods_with_assignments(page, web_base_url):
    from playwright.sync_api import expect

    method = {"label": "確認", "description": "説明の一行目\n二行目"}
    writes = _open_methods(page, web_base_url, templates=[method],
                           connections={_LOCAL: {"name": "社内", "models": []}})
    page.on("dialog", lambda d: d.accept())
    page.locator('#sections a[href="#profiles"]').click()
    form = page.locator('form[data-action="model"]').first
    form.locator('[name="model"]').fill("demo")
    form.get_by_label("チャット", exact=True).check()
    form.locator("summary").click()
    form.get_by_label("未割り当ての調べ方").select_option(label="確認")
    expect(form.get_by_label("利用者向けの説明")).to_have_value(method["description"])
    expect(form.get_by_label("チャット", exact=True)).to_be_checked()
    form.locator('[name="audience"]').select_option("admin")
    form.get_by_role("button", name="登録", exact=True).click()
    expect(page.locator('form[data-model="demo"]')).to_be_visible()
    assert writes[-1]["templates"] == [] and writes[-1]["approved"]
    page.locator('#sections a[href="#model-settings"]').click()
    expect(page.locator("[data-templates]")).to_contain_text("管理者のみ")
    expect(page.locator("[data-assign]")).to_have_count(0)
    expect(page.locator("[data-methods] input[type=radio]")).to_have_count(0)
    page.get_by_role("button", name="確認 を編集").click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("表示名").fill("更新後")
    dialog.get_by_role("button", name="保存", exact=True).click()
    expect(page.get_by_role("button", name="更新後 を編集")).to_be_visible()
    assert writes[-1]["connections"][_LOCAL]["models"][0]["audience"] == "admin"
    page.locator('#sections a[href="#profiles"]').click()
    form.locator("summary").click()
    expect(form.get_by_label("調べ方の表示名")).to_have_value("更新後")
    form.locator('[name="audience"]').select_option("")
    form.get_by_role("button", name="保存", exact=True).click()
    expect(form.locator("summary")).to_contain_text("未設定")
    assert writes[-1]["templates"] == [{**method, "label": "更新後"}]
    assert writes[-1]["connections"][_LOCAL]["models"][0]["label"] == ""
    page.locator('#sections a[href="#model-settings"]').click()
    expect(page.get_by_role("button", name="更新後 のAIを割り当て")).to_be_enabled()


@pytest.mark.slow
def test_check_assignment_uses_displayed_model_and_keeps_unsaved_swap(page, web_base_url):
    from playwright.sync_api import expect

    other = {**_MODEL, "name": "extra", "label": "別の方法", "image": False}
    config = {_LOCAL: {"name": "社内", "models": [_MODEL, other]}}
    checks, posts = {}, []
    writes = _open_methods(page, web_base_url, chat_default=[_LOCAL, "sample"], connections=config)
    job = {"run_id": "step", "kind": "model", "state": "running", "model": "extra", "connection": "社内",
           "total": 1, "results": [], "started_at": "2026-01-01T00:00:00Z"}

    def start(route):
        posts.append(route.request.post_data_json)
        checks[_LOCAL] = {"extra": "ok"}
        pending.append(route)

    pending = []
    def refresh(route):
        if route.request.method != "GET":
            return route.fallback()
        route.fulfill(json={"revision": "test", "checks": checks})

    row = page.locator(".ai-matrix tr.chosen")
    expect(row).to_contain_text("未実施")
    page.route("**/admin/ai", refresh)
    page.route("**/admin/ai/use?background=true", start)
    page.route("**/admin/ops/background", lambda route: route.fulfill(json={"model": job if posts else None}))
    page.get_by_role("button", name="標準 のAIを変更").click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_role("combobox").select_option("1")
    dialog.get_by_role("button", name="入れ替える").click()
    check = row.get_by_role("button", name="動作確認")
    page.once("dialog", lambda d: d.dismiss())
    check.click()
    assert not posts
    prompts = []
    page.once("dialog", lambda d: (prompts.append(d.message), d.accept()))
    check.click()
    expect(page.locator(".admin-ai")).to_have_attribute("inert", "")
    pending[0].fulfill(status=202, json=job)
    expect(page.locator(".admin-ai")).not_to_have_attribute("inert", "")
    expect(check).to_be_disabled()
    assert posts == [{"revision": "test", "model": "extra", "connection": _LOCAL, "purpose": "check", "approved": True}]
    assert "extra" in prompts[0] and "埋め込み" in prompts[0] and "テスト画像" not in prompts[0]
    job.update(state="completed", results=[{"id": "codex.codex", "label": "回答", "status": "ok", "elapsed_ms": 5}])
    expect(row).to_contain_text("成功")
    expect(check).to_be_enabled()
    expect(row).to_contain_text("extra")
    expect(page.get_by_role("button", name="変更を確認して保存")).to_be_enabled()
    assert not writes


def test_reorder_methods_does_not_save_proposed_default(page, web_base_url):
    from playwright.sync_api import expect

    other = {**_MODEL, "name": "extra", "label": "追加"}
    writes = _open_methods(page, web_base_url, connections={_LOCAL: {"name": "社内", "models": [_MODEL, other]}})
    button = page.get_by_role("button", name="調べ方の表示順を変更")
    button.click()
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_role("button", name="標準 を上へ")).to_be_disabled()
    dialog.get_by_role("button", name="追加 を上へ").click()
    expect(dialog.locator("li").first).to_contain_text("追加")
    dialog.get_by_role("button", name="キャンセル").click()
    assert not writes
    button.click()
    dialog.get_by_role("button", name="標準 を下へ").click()
    dialog.get_by_role("button", name="表示順を保存").click()
    expect(page.locator(".ai-matrix tbody tr").first).to_contain_text("追加")
    assert writes == [{"connections": {}, "method_order": ["追加", "標準", "別の候補"],
                       "revision": "test", "approved": True}]
