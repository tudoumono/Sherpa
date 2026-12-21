from __future__ import annotations

import re
import pytest
from mock_api import USER_MEMBER, install_api_mocks
from _admin_settings import ARM_PDF, CHANGED, _admin, _last_put, _save_ok, _view, expect


# ===== 画面の入口・タブ・権限 =====

def test_chat_examples_hint_matches_empty_save_is_hidden_contract(page, web_base_url):
    """空欄のまま保存すると質問例は「非表示」になる実契約と案内文言が一致する。未設定の初回描画は
    基準値と一致し、チャットと個人ファイルのタブに未保存の丸印が付かない。"""
    _admin(page, web_base_url, tab="chat")

    expect(page.locator("#chat-examples-card")).to_contain_text(
        "空欄のまま保存すると質問例は表示されません。組み込みの既定（4例）に戻すには、"
        "下の「未設定に戻す」を押して、「保存」で確定してください。")
    expect(page.locator("#tab-dot-chat")).to_be_hidden()


def test_tab_selection_persists_across_reload_via_url_hash(page, web_base_url):
    _admin(page, web_base_url, tab="ingest")
    expect(page).to_have_url(re.compile(re.escape("#ingest") + r"$"))

    page.reload()
    expect(page.locator('.tab-btn[data-tab="ingest"]')).to_have_attribute("aria-selected", "true")
    expect(page.locator("#tabpanel-ingest")).to_be_visible()
    expect(page.locator("#tabpanel-provider")).to_be_hidden()

    page.goto(f"{web_base_url}/admin-settings.html#no-such-tab")
    expect(page.locator('.tab-btn[data-tab="provider"]')).to_have_attribute("aria-selected", "true")
    expect(page.locator("#tabpanel-provider")).to_be_visible()


def test_denied_for_non_admin(page, web_base_url):
    _admin(page, web_base_url, user=USER_MEMBER, wait_loaded=False)   # 管理者以外は設定を読み込まない

    expect(page.locator("#access-denied")).to_be_visible()
    expect(page.locator("#main-content")).to_be_hidden()
    expect(page.locator("#save-bar")).to_be_hidden()


@pytest.mark.parametrize("kw,admin_nav_count", [({}, None), ({"user": USER_MEMBER}, 0)],
                         ids=["admin", "member"])
def test_nav_system_admin_only_for_admin(page, web_base_url, kw, admin_nav_count):
    install_api_mocks(page, **kw)
    page.goto(f"{web_base_url}/home.html")

    nav = page.locator("#sherpa-nav")
    expect(nav.locator('a[href="settings.html"]')).to_have_count(0)
    expect(nav.get_by_role("link", name="マイワークスペース", exact=True)).to_be_visible()
    if admin_nav_count is None:
        expect(nav.get_by_text("システム管理", exact=True)).to_be_visible()
    else:
        expect(nav.get_by_text("システム管理", exact=True)).to_have_count(admin_nav_count)


def test_embed_tab_bar_renders_real_tabs_with_lazy_iframes(page, web_base_url):
    """ユーザー管理・利用統計・監査ログ・システム状態は旧リンクでなく本物のタブ（role="tab"）で、
    選ぶまで iframe は src を持たない。"""
    _admin(page, web_base_url)

    expect(page.locator('#admin-tabs a.tab-link')).to_have_count(0)
    embed_btns = page.locator(
        '#admin-tabs .tab-btn[data-tab="users"], #admin-tabs .tab-btn[data-tab="usage-page"], '
        '#admin-tabs .tab-btn[data-tab="audit"], #admin-tabs .tab-btn[data-tab="status"]')
    expect(embed_btns).to_have_count(4)
    for tab_key in ("users", "usage-page", "audit", "status"):
        btn = page.locator(f'#admin-tabs .tab-btn[data-tab="{tab_key}"]')
        expect(btn).to_have_attribute("role", "tab")
        assert btn.get_attribute("href") is None
        expect(btn).to_have_attribute("aria-selected", "false")
    for frame_id in ("embed-frame-users", "embed-frame-usage-page",
                     "embed-frame-audit", "embed-frame-status"):
        assert page.locator(f"#{frame_id}").get_attribute("src") is None


def test_embed_tab_click_stays_on_page_and_loads_only_selected_iframe(page, web_base_url):
    """埋め込みタブは URL のハッシュだけが変わり、未保存の変更があっても確認ダイアログは出ない。
    選んだタブの iframe だけ `?embed=1` 付きの src を持つ。"""
    _admin(page, web_base_url, tab="ingest")
    page.locator(ARM_PDF).uncheck()
    expect(page.locator("#tab-dot-ingest")).to_be_visible()

    page.locator('.tab-btn[data-tab="status"]').click()   # ダイアログ未登録でも出ない想定

    expect(page).to_have_url(f"{web_base_url}/admin-settings.html#status")
    expect(page.locator("#tabpanel-status")).to_be_visible()
    expect(page.locator("#tabpanel-status iframe.embed-frame")).to_be_visible()
    expect(page.locator('.tab-btn[data-tab="status"]')).to_have_attribute("aria-selected", "true")
    expect(page.locator("#embed-frame-status")).to_have_attribute("src", "status.html?embed=1")
    for frame_id in ("embed-frame-users", "embed-frame-usage-page", "embed-frame-audit"):
        assert page.locator(f"#{frame_id}").get_attribute("src") is None

    for btn, frame, src in (
            ('.tab-btn[data-tab="users"]', "#embed-frame-users", "admin-users.html?embed=1"),
            ('.tab-btn[data-tab="usage-page"]', "#embed-frame-usage-page", "usage.html?embed=1"),
            ('.tab-btn[data-tab="audit"]', "#embed-frame-audit", "audit.html?embed=1")):
        page.locator(btn).click()
        expect(page.locator(frame)).to_have_attribute("src", src)


@pytest.mark.parametrize("path,embedded", [("/admin-users.html", False), ("/admin-users.html?embed=1", True)],
                         ids=["standalone", "embed"])
def test_admin_users_embed_param_hides_own_nav(page, web_base_url, path, embedded):
    install_api_mocks(page)
    page.goto(f"{web_base_url}{path}")

    if embedded:
        expect(page.locator("html")).to_have_class("embedded")
        expect(page.locator("sherpa-topbar")).to_be_hidden()
        expect(page.locator("#user-tbody tr").first).to_be_visible()
    else:
        expect(page.locator("sherpa-topbar")).to_be_visible()
        expect(page.locator("#sherpa-nav")).to_be_visible()
        assert page.evaluate("document.documentElement.classList.contains('embedded')") is False


# ===== 保存の差分送信（触った項目だけ・元に戻せば送らない） =====

@pytest.mark.parametrize("key_set", [False, True], ids=["no-key", "key-set"])
def test_save_without_touching_anything_sends_empty_body(page, web_base_url, key_set):
    """何も触らずに保存すると body は空（含めると後で既定が変わっても固定値に追従できなくなる）。"""
    view = _view()
    view["cloud"]["openai_key_set"] = key_set
    records = _admin(page, web_base_url, system_settings=view)

    _save_ok(page)
    put = _last_put(records)
    for key in ("arms_enabled", "legacy_backend", "rag_llm_render", "vlm", "cloud_provider",
                "openai_api_key", "openai_endpoint_kind",
                "openai_base_url", "openai_auth_header", "openai_api_version"):
        assert key not in put
    assert put == {}


def test_ingest_tab_renders_arms_and_saves_touched_arms(page, web_base_url):
    records = _admin(page, web_base_url, tab="ingest")

    arms = page.locator("#arms-list input[type=checkbox]")
    expect(arms).to_have_count(3)
    expect(page.locator("#arms-list")).to_contain_text("Office 文書から直接読み取り")
    expect(page.locator("#arms-list")).to_contain_text("PDF の文字を抽出")
    expect(page.locator("#arms-list")).to_contain_text("画像・スキャン文書を AI が見て読み取り")
    expect(page.locator("#arms-list input[data-arm='vision']")).to_be_enabled()
    expect(page.locator("#arms-status")).to_contain_text("既定")
    expect(page.locator("#prices-body")).to_have_count(0)   # コスト単価表・為替は撤去済み
    expect(page.locator("#usd-jpy")).to_have_count(0)

    page.locator(ARM_PDF).uncheck()
    _save_ok(page)
    put = _last_put(records)
    assert put["arms_enabled"] == ["ooxml"]
    assert "token_prices" not in put and "usd_jpy" not in put
    expect(page.locator("#arms-status")).to_contain_text("固定中")


@pytest.mark.parametrize("selector,put_key", [(ARM_PDF, "arms_enabled"),
                                              ("#rag-llm-render", "rag_llm_render")],
                         ids=["arms", "rag-llm-render"])
def test_ingest_toggle_reverted_hides_dot_and_omits_key(page, web_base_url, selector, put_key):
    """ダーティ判定は render() 時点の基準値との差で行う。元へ戻すと丸印も PUT 対象からも外れる。"""
    records = _admin(page, web_base_url, tab="ingest")

    box = page.locator(selector)
    box.uncheck()
    expect(page.locator("#tab-dot-ingest")).to_be_visible()
    box.check()
    expect(page.locator("#tab-dot-ingest")).to_be_hidden()

    _save_ok(page)
    assert put_key not in _last_put(records)


def test_rag_llm_render_card_plain_language_cost_notice_and_toggle(page, web_base_url):
    """検索用文書の整形カードは専門用語を出さず利用料を明示し、オフにすると "off" を送る。"""
    records = _admin(page, web_base_url, tab="ingest")

    card = page.locator("#rag-llm-render-card")
    expect(card).to_be_visible()
    expect(card).to_contain_text("利用料が発生します")
    expect(card).not_to_contain_text("LLM")
    expect(card).not_to_contain_text("rag.md")
    expect(page.locator("#rag-llm-render")).to_be_checked()
    expect(page.locator("#rag-llm-render-status")).to_contain_text("既定に従っています")

    page.locator("#rag-llm-render").uncheck()
    _save_ok(page)
    assert _last_put(records)["rag_llm_render"] == "off"


def _hl_ingest(v):
    v["arms"]["configured"] = ["ooxml"]
    v["arms"]["enabled"] = ["ooxml"]


def _hl_rag(v):
    v["rag_llm_render"] = {"configured": "off", "effective": False, "default": True,
                           "options": ["on", "off"]}


def _hl_budget(v):
    v["agentic_budget"]["per_result"] = {"configured": 100_000, "effective": 100_000, "default": 262144}


@pytest.mark.parametrize("tab,patch,selector,cls", [
    ("ingest", _hl_ingest, "#arms-list", "cfg-changed"),
    ("ingest", _hl_rag, "#rag-llm-render-card", CHANGED),
    ("research", _hl_budget, "#agentic-budget-per-result", CHANGED),
], ids=["arms", "rag-llm-render", "agentic-budget"])
def test_highlight_only_items_that_differ_from_default(page, web_base_url, tab, patch, selector, cls):
    view = _view()
    patch(view)
    _admin(page, web_base_url, tab=tab, system_settings=view)

    if selector == "#rag-llm-render-card":
        expect(page.locator("#rag-llm-render")).not_to_be_checked()
        expect(page.locator("#rag-llm-render-status")).to_contain_text("固定中")
    expect(page.locator(selector)).to_have_class(cls)


@pytest.mark.slow
def test_log_settings_prevent_early_deletion_without_confirmation(page, web_base_url):
    records = _admin(page, web_base_url, tab="logs")
    expect(page.locator("#logs-rows")).to_contain_text("api.log")
    expect(page.locator("#log-retention-days")).to_have_attribute("placeholder", "30")
    page.locator("#log-total-mb").fill("20")
    page.locator("#save").click()
    expect(page.locator("#msg")).to_contain_text("分割サイズ")
    page.locator("#log-max-mb").fill("10")
    page.locator("#log-retention-days").fill("7")
    page.once("dialog", lambda d: d.dismiss())
    page.locator("#save").click()
    expect(page.locator("#msg")).to_contain_text("取り消しました")
    assert not records["admin_settings_put"]
    page.once("dialog", lambda d: d.accept())
    with page.expect_request(lambda r: r.method == "PUT" and r.url.endswith("/admin/settings")) as request:
        _save_ok(page)
    assert "x-slouch-logs-before" in request.value.headers
    assert _last_put(records) == {"log_total_mb": 20, "log_max_mb": 10, "log_retention_days": 7}
    page.locator('[data-reset-tab="logs"]').click()
    _save_ok(page)
    assert _last_put(records) == {"log_total_mb": None, "log_max_mb": None, "log_retention_days": None}


@pytest.mark.slow
def test_log_settings_remain_editable_when_status_unavailable(page, web_base_url):
    records = _admin(page, web_base_url)
    page.route("**/admin/log-status", lambda route: route.fulfill(status=503, json={"detail": "unavailable"}))
    page.locator("#tab-btn-logs").click()
    expect(page.locator("#logs-total")).to_contain_text("取得できません")
    page.locator("#log-usage-retention-days").fill("60")
    _save_ok(page)
    assert _last_put(records) == {"log_usage_retention_days": 60}
