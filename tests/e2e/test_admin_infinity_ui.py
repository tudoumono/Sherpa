"""接続先の登録・削除と、Infinity のキー・モデル・用途の指定。"""
from __future__ import annotations

import pytest
from mock_api import SYSTEM_SETTINGS_VIEW, install_api_mocks

_OLLAMA = "http://localhost:11434"
_INFINITY = "https://search.example.invalid:7997"
_PLAIN = "http://search.example.invalid:7998"
_KEY = "sample-input"


def _config(**overrides):
    return {
        "revision": "r", "uses": [], "indices": [], "checks": {}, "image": {"ollama": True}, "embed": [_OLLAMA, "current"],
        "cloud_endpoint": {"kind": "openai", "base_url": "https://api.example.invalid/v1"},
        "assignments": {"embed": None, "rerank": None}, "infinity_key_set": [_INFINITY],
        "connections": {
            _INFINITY: {"name": "検索B", "kind": "infinity", "models": [
                {"name": "vector", "embed": True, "rerank": False}, {"name": "order", "embed": False, "rerank": True}]},
            _OLLAMA: {"name": "社内A", "models": [{"name": "current", "embed": True}]},
            _PLAIN: {"name": "検索A", "kind": "infinity", "models": []},
        }, **overrides}


def _open(page, web_base_url, config, screen):
    install_api_mocks(page, system_settings={**SYSTEM_SETTINGS_VIEW, "search_embed_timeout_s": {
        "configured": None, "default": 10, "effective": 10, "min": 1, "max": 60}})
    writes, uses, prompts = [], [], []

    def registry(route):
        if route.request.method == "PUT":
            writes.append(route.request.post_data_json)
            config["connections"] = writes[-1]["connections"]
            return route.fulfill(json={"ok": True})
        route.fulfill(json=config)

    def use(route):
        body = route.request.post_data_json
        uses.append(body)
        purpose = body["purpose"].removesuffix("_reset")
        config["assignments"][purpose] = [body["connection"], body["model"]] if body["model"] else None
        route.fulfill(json={"ok": True})

    page.route("**/admin/ai", registry)
    page.route("**/admin/ai/use", use)
    page.on("dialog", lambda d: (prompts.append(d.message), d.accept()))
    page.goto(f"{web_base_url}/admin.html#{screen}")
    return writes, uses, prompts


def test_register_infinity_with_key_and_clear_it_when_url_changes(page, web_base_url):
    from playwright.sync_api import expect

    config = _config(connections={}, infinity_key_set=[])
    writes, _, prompts = _open(page, web_base_url, config, "connections")
    page.get_by_text("新しい接続先を入力").click()
    form = page.locator('form[data-action="add"]')
    secret, url = form.locator('[name="secret"]'), form.locator('[name="url"]')
    save = form.get_by_role("button", name="登録", exact=True)
    expect(form.get_by_role("button", name="保存前に接続確認")).to_be_hidden()
    form.get_by_label("表示名").fill("検索用")
    url.fill(_PLAIN)
    secret.fill(_KEY)
    save.click()
    expect(form.locator("output")).to_contain_text("https:// の接続先だけ")
    assert not writes

    url.fill(_INFINITY)
    expect(secret).to_have_value("")
    secret.fill(_KEY)
    form.locator('[name="kind"]').select_option("ollama")
    expect(secret).to_be_hidden()
    expect(form.get_by_role("button", name="保存前に接続確認")).to_be_visible()
    form.locator('[name="kind"]').select_option("infinity")
    expect(secret).to_have_value("")

    secret.fill(_KEY)
    save.click()
    expect(page.locator(f'form[data-addr="{_INFINITY}"]')).to_be_visible()
    assert writes == [{"revision": "r", "infinity_keys": {_INFINITY: _KEY},
                       "connections": {_INFINITY: {"name": "検索用", "kind": "infinity", "models": []}}}]
    assert _KEY not in page.content() and not any(_KEY in text for text in prompts)


@pytest.mark.slow
def test_infinity_key_is_kept_replaced_or_removed_without_being_shown(page, web_base_url):
    from playwright.sync_api import expect

    writes, _, prompts = _open(page, web_base_url, _config(), "connections")
    row = page.locator(f'form[data-addr="{_INFINITY}"]')
    save = row.get_by_role("button", name="変更を保存")
    status = page.locator(".admin-ai > [role=status]")

    def edit():
        row.get_by_text("編集", exact=True).click()
        expect(save).to_be_visible()

    expect(row).to_contain_text("専用 API キー（登録済み）")
    plain = page.locator(f'form[data-addr="{_PLAIN}"]')
    expect(plain).to_contain_text("API キーを登録できません")
    expect(plain.locator('[name="secret"]')).to_have_count(0)
    edit()
    row.get_by_label("表示名").fill("改名")
    save.click()
    expect(row.locator("strong").first).to_have_text("改名")
    assert "infinity_keys" not in writes[0]

    edit()
    row.locator('[name="secret"]').fill(_KEY)
    row.get_by_role("button", name="接続確認").click()
    expect(row.locator("output")).to_contain_text("先に変更を保存")
    row.get_by_label("保存したキーを削除する").check()
    save.click()
    expect(row.locator("output")).to_contain_text("同時に行えません")
    assert len(writes) == 1 and not prompts
    row.get_by_label("保存したキーを削除する").uncheck()
    save.click()
    expect(status).to_have_text("保存しました。")
    edit()
    row.get_by_label("保存したキーを削除する").check()
    save.click()
    expect(status).to_have_text("保存しました。")
    assert [w.get("infinity_keys") for w in writes] == [None, {_INFINITY: _KEY}, {_INFINITY: ""}]
    assert len(prompts) == 1 and "キーを削除" in prompts[0] and _KEY not in prompts[0]
    assert _KEY not in page.content()


def test_connections_sort_keeps_input_and_marks_infinity_as_not_in_use(page, web_base_url):
    from playwright.sync_api import expect

    config = _config(uses=[[_INFINITY, "vector", "embed", "次回の検索データ作成（埋め込み）"]])
    _open(page, web_base_url, config, "connections")
    names = page.locator('form[data-action="edit"] > div > strong')
    expect(names).to_have_text(["社内A", "検索A", "検索B"])
    expect(page.locator("[data-connection-list] h4")).to_have_count(2)
    row = page.locator(f'form[data-addr="{_INFINITY}"]')
    expect(row).to_contain_text("現在の検索には使っていません")
    expect(row).not_to_contain_text("使用中")
    row.get_by_text("編集", exact=True).click()
    row.get_by_label("表示名").fill("入力中")
    page.get_by_label("並び順").select_option("name")
    expect(page.locator("[data-connection-list] h4")).to_have_count(0)
    expect(row.get_by_label("表示名")).to_have_value("入力中")


@pytest.mark.parametrize("screen", ["connections", "vector-settings"])
def test_published_infinity_model_is_shown_as_in_use(page, web_base_url, screen):
    from playwright.sync_api import expect

    config = _config(assignments={"embed": [_INFINITY, "vector"], "rerank": None}, uses=[
        [_INFINITY, "vector", "embed", "次回の検索データ作成（埋め込み）"],
        [_INFINITY, "vector", "embed", "公開中の検索データB"], [_OLLAMA, "current", "embed", "待機中の検索データA"]])
    _open(page, web_base_url, config, screen)
    if screen == "connections":
        usage = page.locator(f'form[data-addr="{_INFINITY}"] [data-usage]')
        expect(usage).to_contain_text("使用中公開中の検索データB")
        expect(usage).to_contain_text("割り当てを保存済み次回の検索データ作成")
        expect(usage).not_to_contain_text("現在の検索には使っていません")
        return
    rows = page.locator("[data-published-use]")
    expect(rows).to_contain_text(["公開中の検索データB", "待機中の検索データA"])
    expect(rows.first).to_contain_text(_INFINITY)
    expect(page.locator('[data-saved-use="embed"]')).to_contain_text("検索データで使用中です")


def test_remove_connection_shows_impact_and_blocks_active_rows(page, web_base_url):
    from playwright.sync_api import expect

    config = _config(
        cloud_endpoint={"kind": "azure", "base_url": "https://sample.example.com/openai/v1"},
        connections={"cloud": {"name": "試験用", "models": []}, _OLLAMA: {"name": "社内", "models": []}},
        removals={"cloud": {"revision": "test", "message": "中央 API キーを削除します。"},
                  _OLLAMA: {"reason": "埋め込みに別の接続先を選んでください。"}})
    calls = []

    def remove(route):
        calls.append(route.request.post_data_json)
        del config["connections"]["cloud"]
        route.fulfill(json={"ok": True})

    _, _, prompts = _open(page, web_base_url, config, "connections")
    page.route("**/admin/ai/connections/remove", remove)
    row, cloud = (page.locator(f'form[data-addr="{addr}"]') for addr in (_OLLAMA, "cloud"))
    for item in (row, cloud):
        item.get_by_text("編集", exact=True).click()
    expect(row.get_by_role("button", name="削除")).to_be_disabled()
    expect(row).to_contain_text("埋め込みに別の接続先")
    page.evaluate("window.confirm = message => { window.shown = message; return false; }")
    delete = cloud.get_by_role("button", name="削除")
    delete.click()
    shown = page.evaluate("window.shown")
    assert "中央 API キー" in shown and "sample.example.com" in shown and not calls
    page.evaluate("window.confirm = () => true")
    delete.click()
    expect(cloud).to_have_count(0)
    assert calls == [{"connection": "cloud", "revision": "test", "approved": True}] and not prompts


def test_register_and_check_infinity_model_for_search_only(page, web_base_url):
    from playwright.sync_api import expect

    writes, _, prompts = _open(page, web_base_url, _config(), "profiles")
    checks = []

    def start(route):
        checks.append(route.request.post_data_json)
        route.fulfill(status=202, json={"run_id": "x", "kind": "model", "state": "completed", "total": 1, "results": [],
                                        "model": "demo", "connection": "検索B", "started_at": "2026-01-01T00:00:00Z"})

    page.route("**/admin/ai/use?background=true", start)
    form = page.locator(f'form[data-addr="{_INFINITY}"][data-model=""]')
    form.locator('[name="model"]').fill("demo")
    for name in ("chat", "image", "audience"):
        expect(form.locator(f'[name="{name}"]')).to_have_count(0)
    form.get_by_label("再ランキング").check()
    form.get_by_role("button", name="動作確認").click()
    expect(page.locator(".ops-progress")).to_contain_text("demo")
    item = {"name": "demo", "chat": False, "embed": False, "rerank": True, "image": False, "external": False,
            "audience": "", "label": "", "description": ""}
    assert checks == [{"revision": "r", "connection": _INFINITY, "model": "demo", "draft": item,
                       "approved": True, "purpose": "check"}]
    assert "再ランキング用の架空の質問と候補" in prompts[0]
    form.get_by_role("button", name="登録", exact=True).click()
    expect(page.locator('form[data-model="demo"]')).to_be_visible()
    assert writes[0]["connections"][_INFINITY]["models"][-1] == item
    assert "rerank" not in writes[0]["connections"][_OLLAMA]["models"][0]


def test_saved_infinity_model_is_checked_as_registered_until_edited(page, web_base_url):
    from playwright.sync_api import expect

    _open(page, web_base_url, _config(), "profiles")
    checks = []

    def start(route):
        checks.append(route.request.post_data_json)
        route.fulfill(status=202, json={"run_id": f"x{len(checks)}", "kind": "model", "state": "completed", "total": 1,
                                        "results": [], "model": "vector", "connection": "検索B",
                                        "started_at": "2026-01-01T00:00:00Z"})

    page.route("**/admin/ai/use?background=true", start)
    form = page.locator(f'form[data-addr="{_INFINITY}"][data-model="vector"]')
    name, rerank = form.locator('[name="model"]'), form.get_by_label("再ランキング")

    def check():
        with page.expect_response("**/admin/ai/use?background=true"):
            form.get_by_role("button", name="動作確認").click()
        expect(form.locator("output")).to_have_text("")

    check()
    rerank.check()
    check()
    rerank.uncheck()
    name.fill("renamed")
    check()
    assert checks[0] == {"revision": "r", "connection": _INFINITY, "model": "vector", "approved": True, "purpose": "check"}
    assert [(c["draft"]["name"], c["draft"]["embed"], c["draft"]["rerank"]) for c in checks[1:]] == [
        ("vector", True, True), ("renamed", True, False)]


@pytest.mark.parametrize(("purpose", "model"), [("embed", "vector"), ("rerank", "order")])
def test_infinity_assignment_is_saved_and_released_without_replacing_current(page, web_base_url, purpose, model):
    from playwright.sync_api import expect

    _, uses, prompts = _open(page, web_base_url, _config(), "vector-settings")
    label = {"embed": "埋め込みのモデルを変更", "rerank": "再ランキングのモデルを変更"}[purpose]
    page.locator(f'summary[aria-label="{label}"]').click()
    page.locator(f'form[data-action="{purpose}"][data-model="{model}"]').get_by_role("button", name="指定を保存").click()
    saved = page.locator(f'[data-saved-use="{purpose}"]')
    expect(saved).to_contain_text(model)
    expect(saved).to_contain_text({"embed": "公開するまで現在の検索には使いません",
                                   "rerank": "通常の検索結果の並び順は変わりません"}[purpose])
    screen = page.locator("#screen")
    expect(screen).to_contain_text("現在のモデルcurrent")
    if purpose == "rerank":
        expect(screen).to_contain_text("現在のモデルorder")
        expect(screen).not_to_contain_text("現在のモデル使わない")
    else:
        expect(screen).to_contain_text("現在のモデル使わない")
    assert "現在の取り込みと検索は変わりません" in prompts[0] and "料金は接続先の契約によります" in prompts[0]
    saved.get_by_role("button", name="指定を解除").click()
    expect(saved).to_have_count(0)
    expect(screen).to_contain_text("現在のモデル使わない")
    common = {"revision": "r", "approved": True}
    assert uses[0] == {**common, "connection": _INFINITY, "model": model, "draft": None, "purpose": purpose}
    assert uses[1] == {**common, "connection": "", "model": "", "purpose": f"{purpose}_reset"}
