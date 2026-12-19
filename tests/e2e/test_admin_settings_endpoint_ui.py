from __future__ import annotations

import copy
import pytest
from mock_api import SYSTEM_SETTINGS_VIEW, install_api_mocks
from _admin_page import goto_admin_settings
from _admin_settings import (
    AZURE_URL, EMBED_SEL, OLLAMA_CHAT_SEL, OPENAI_CHAT_SEL, _admin, _azure_kind_only_view, _azure_view,
    _last_put, _ollama_chat_view, _save_ok, _view, expect, open_advanced, open_tab,
)


# ===== OpenAI 互換 API の接続先と埋め込みデプロイ名 =====

def test_openai_endpoint_switch_to_azure_reveals_fields_and_saves(page, web_base_url):
    records = _admin(page, web_base_url)

    page.locator("input[data-openai-endpoint-kind='azure']").check()
    expect(page.locator("#openai-endpoint-fields")).to_be_visible()
    open_advanced(page, "tabpanel-provider")
    page.locator("#openai-endpoint-base-url").fill(AZURE_URL)
    page.locator("#openai-endpoint-auth-header").select_option("api-key")
    page.locator("#openai-endpoint-api-version").fill("2026-05-01-preview")
    _save_ok(page)
    put = _last_put(records)
    assert put["openai_endpoint_kind"] == "azure"
    assert put["openai_base_url"] == AZURE_URL
    assert put["openai_auth_header"] == "api-key"
    assert put["openai_api_version"] == "2026-05-01-preview"


def test_openai_endpoint_switch_back_to_openai_preserves_detail_fields(page, web_base_url):
    """本家へ戻して保存しても base URL 等の詳細欄は null 化せず送らない（kind のみ送る）。"""
    records = _admin(page, web_base_url, system_settings=_azure_view())

    expect(page.locator("input[data-openai-endpoint-kind='azure']")).to_be_checked()
    expect(page.locator("#openai-endpoint-base-url")).to_have_value(AZURE_URL)
    page.locator("input[data-openai-endpoint-kind='openai']").check()
    expect(page.locator("#openai-endpoint-fields")).to_be_hidden()
    _save_ok(page)
    put = _last_put(records)
    assert put["openai_endpoint_kind"] == "openai"
    for key in ("openai_base_url", "openai_auth_header", "openai_api_version"):
        assert key not in put


@pytest.mark.parametrize("selector,op,value,put_key", [
    ("#openai-endpoint-auth-header", "select", "api-key", "openai_auth_header"),
    ("#openai-endpoint-api-version", "fill", "2026-06-01-preview", "openai_api_version"),
], ids=["auth-header", "api-version"])
def test_openai_endpoint_detail_field_alone_change_is_saved(page, web_base_url, selector, op, value, put_key):
    """「詳細」折りたたみの中の項目だけを変えても保存される（監視は値そのもので判定する）。"""
    records = _admin(page, web_base_url, tab="provider", adv=True, system_settings=_azure_view())

    field = page.locator(selector)
    field.select_option(value) if op == "select" else field.fill(value)
    _save_ok(page)
    put = _last_put(records)
    assert put["openai_endpoint_kind"] == "azure"
    assert put[put_key] == value
    assert put["openai_base_url"] == AZURE_URL


def test_openai_endpoint_embed_deployment_updates_model_catalog(page, web_base_url):
    """埋め込みのデプロイ名欄は model_catalog（openai/embed）へ直接反映し、接続先ラジオには触れない。"""
    records = _admin(page, web_base_url, system_settings=_azure_kind_only_view())

    expect(page.locator("#openai-endpoint-fields")).to_be_visible()
    page.locator("#openai-endpoint-embed-deployment").fill("my-embed-deployment")
    _save_ok(page)
    put = _last_put(records)
    assert "openai_endpoint_kind" not in put
    cell = put["model_catalog"]["openai"]["embed"]
    assert cell["default"] == "my-embed-deployment"
    assert "my-embed-deployment" in cell["allowed"]


def test_embed_deployment_catalog_tab_change_syncs_to_provider_field(page, web_base_url):
    records = _admin(page, web_base_url, tab="models", system_settings=_azure_kind_only_view())

    page.locator(EMBED_SEL).select_option("text-embedding-3-large")
    open_tab(page, "provider")
    expect(page.locator("#openai-endpoint-embed-deployment")).to_have_value("text-embedding-3-large")

    _save_ok(page)
    put = _last_put(records)
    assert put["model_catalog"]["openai"]["embed"]["default"] == "text-embedding-3-large"
    assert "openai_endpoint_kind" not in put


@pytest.mark.parametrize("catalog_first", [True, False], ids=["field-last", "catalog-last"])
def test_embed_deployment_last_touched_field_wins_on_save(page, web_base_url, catalog_first):
    """カタログの既定と埋め込みデプロイ名欄の両方を編集したら、後から触った方が保存される。"""
    records = _admin(page, web_base_url, system_settings=_azure_kind_only_view())

    def edit_catalog():
        open_tab(page, "models")
        page.locator(EMBED_SEL).select_option("text-embedding-3-large")

    def edit_field(value):
        open_tab(page, "provider")
        page.locator("#openai-endpoint-embed-deployment").fill(value)

    if catalog_first:
        edit_catalog()
        edit_field("later-typed-deployment")
        want = "later-typed-deployment"
    else:
        edit_field("earlier-typed-deployment")
        edit_catalog()
        want = "text-embedding-3-large"
    _save_ok(page)
    assert _last_put(records)["model_catalog"]["openai"]["embed"]["default"] == want


def test_embed_deployment_typing_commits_only_final_value(page, web_base_url):
    """逐次入力の途中値（'d'・'de'…）は allowed に入れず、確定（change）した最終値だけを反映する。"""
    records = _admin(page, web_base_url, system_settings=_azure_kind_only_view())

    field = page.locator("#openai-endpoint-embed-deployment")
    field.fill("")
    field.press_sequentially("deploy-x")
    page.locator("#openai-endpoint-base-url").click()   # blur＝確定
    _save_ok(page)
    cell = _last_put(records)["model_catalog"]["openai"]["embed"]
    assert cell["default"] == "deploy-x"
    assert cell["allowed"].count("deploy-x") == 1
    for partial in ("d", "de", "dep", "depl", "deplo", "deploy", "deploy-"):
        assert partial not in cell["allowed"]


def test_embed_deployment_single_change_event_lights_dot_immediately(page, web_base_url):
    """確定（change）したその1イベントだけで未保存丸印が付く。Tab はフォーカス移動のみで別イベントを
    起こさないため、状態更新が dirty 判定より先に済んでいることを厳密に確かめられる。"""
    _admin(page, web_base_url, system_settings=_azure_kind_only_view())

    expect(page.locator("#tab-dot-provider")).to_be_hidden()
    field = page.locator("#openai-endpoint-embed-deployment")
    field.fill("one-shot-deployment")
    field.press("Tab")
    expect(page.locator("#tab-dot-provider")).to_be_visible()


def test_provider_tab_reset_keeps_other_tabs_unsaved_catalog_draft(page, web_base_url):
    """接続先タブのリセットは、使えるモデルタブの未保存の編集を消さない。保存では両方が反映される。"""
    records = _admin(page, web_base_url, system_settings=_azure_kind_only_view())
    open_tab(page, "models")
    page.locator(OPENAI_CHAT_SEL).select_option("gpt-5.4-mini")
    open_tab(page, "provider")
    page.locator('[data-reset-tab="provider"]').click()

    expect(page.locator("#tab-reset-res-provider")).to_contain_text("既定の値を入れました")
    open_tab(page, "models")
    expect(page.locator(OPENAI_CHAT_SEL)).to_have_value("gpt-5.4-mini")
    expect(page.locator("#tab-dot-models")).to_be_visible()
    _save_ok(page)
    assert _last_put(records)["model_catalog"]["openai"]["chat"]["default"] == "gpt-5.4-mini"


def test_provider_reset_fills_embed_and_save_drops_it_but_keeps_other_saved_cells(page, web_base_url):
    view = _view()
    view["model_catalog"]["configured"] = {"openai": {
        "chat": {"allowed": ["gpt-5.5", "gpt-5.4-mini"], "default": "gpt-5.4-mini"},
        "embed": {"allowed": ["text-embedding-3-small", "custom-embed-deployment"],
                  "default": "custom-embed-deployment"}}}
    view["model_catalog"]["effective"]["openai"]["chat"]["default"] = "gpt-5.4-mini"
    view["model_catalog"]["effective"]["openai"]["embed"] = {
        "allowed": ["text-embedding-3-small", "custom-embed-deployment"],
        "default": "custom-embed-deployment"}
    records = _admin(page, web_base_url, system_settings=view)
    expect(page.locator("#openai-endpoint-embed-deployment")).to_have_value("custom-embed-deployment")

    page.locator('[data-reset-tab="provider"]').click()
    expect(page.locator("#tab-reset-res-provider")).to_contain_text("既定の値を入れました")
    expect(page.locator("#openai-endpoint-embed-deployment")).to_have_value("text-embedding-3-small")
    expect(page.locator("#tab-dot-provider")).to_be_visible()
    assert records["admin_settings_put"] == []

    _save_ok(page)
    assert _last_put(records)["model_catalog"] == {
        "openai": {"chat": {"allowed": ["gpt-5.5", "gpt-5.4-mini"], "default": "gpt-5.4-mini"}}}


def test_normal_save_after_reset_does_not_refix_cleared_or_untouched_cells(page, web_base_url):
    """リセットで既定へ戻した embed や触っていないセルは、後の保存で既定値として明示固定されない。"""
    view = _ollama_chat_view()
    embed = {"allowed": ["text-embedding-3-small", "custom-embed-deployment"],
             "default": "custom-embed-deployment"}
    view["model_catalog"]["configured"] = {"openai": {"embed": embed}}
    view["model_catalog"]["effective"]["openai"]["embed"] = embed
    records = _admin(page, web_base_url, system_settings=view)

    page.locator('[data-reset-tab="provider"]').click()
    expect(page.locator("#tab-reset-res-provider")).to_contain_text("既定の値を入れました")
    assert records["admin_settings_put"] == []

    open_tab(page, "models")
    page.locator(OLLAMA_CHAT_SEL).select_option("llama3.1")
    _save_ok(page)
    put = _last_put(records)["model_catalog"]
    assert put == {"ollama": {"chat": {"allowed": ["qwen2.5", "llama3.1"], "default": "llama3.1"}}}
    assert "openai" not in put


@pytest.mark.parametrize("saved_default,edit_openai", [("gpt-5.4-mini", True), ("gpt-5.5", False)],
                         ids=["reverted-to-builtin-omitted", "untouched-at-builtin-preserved"])
def test_models_save_provenance_of_cells_equal_to_builtin_default(page, web_base_url, saved_default,
                                                                  edit_openai):
    """組み込み既定と同値へ選び直したセルは送らない（既定への追従に戻る）一方、同値で明示保存済みの
    未編集セルは落とさない（将来の既定変更に管理者操作なしで追従してしまわない）。"""
    view = _ollama_chat_view()
    view["model_catalog"]["configured"] = {"openai": {"chat": {
        "allowed": ["gpt-5.5", "gpt-5.4-mini"], "default": saved_default}}}
    view["model_catalog"]["effective"]["openai"]["chat"]["default"] = saved_default
    records = _admin(page, web_base_url, tab="models", system_settings=view)

    if edit_openai:
        page.locator(OPENAI_CHAT_SEL).select_option("gpt-5.5")
    page.locator(OLLAMA_CHAT_SEL).select_option("llama3.1")
    _save_ok(page)
    put = _last_put(records)["model_catalog"]
    assert put["ollama"]["chat"]["default"] == "llama3.1"
    if edit_openai:
        assert "openai" not in put
    else:
        assert put["openai"]["chat"]["default"] == "gpt-5.5"


def test_openai_endpoint_test_button_sends_input_values_without_saving(page, web_base_url):
    records = _admin(page, web_base_url)

    page.locator("input[data-openai-endpoint-kind='azure']").check()
    page.locator("#openai-endpoint-base-url").fill(AZURE_URL)
    page.locator("#openai-endpoint-test").click()

    expect(page.locator("#openai-endpoint-test-res")).to_contain_text("接続OK")
    body = records["admin_openai_endpoint_test"][-1]
    assert body["provider"] == "openai"
    assert body["openai_endpoint_kind"] == "azure"
    assert body["openai_base_url"] == AZURE_URL
    assert records["admin_settings_put"] == []


def test_central_ollama_test_button_sends_input_url_without_saving(page, web_base_url):
    """既定接続先の横の接続テストは、入力中の別のパソコンの URL をそのまま試し、保存しない。"""
    records = _admin(page, web_base_url)

    page.locator("#cloud-ollama-url").fill("http://10.9.9.21:11434")
    page.locator("#cloud-ollama-test").click()

    res = page.locator("#cloud-ollama-test-res")
    expect(res).to_contain_text("接続OK（10.9.9.21:11434）")
    expect(res).to_contain_text("qwen2.5:latest")
    expect(res).to_contain_text("未取得: nomic-embed-text")
    expect(res).to_contain_text("道具の呼び出しに対応していないモデル: gemma3:12b")
    assert records["admin_ollama_test"][-1] == {"ollama_url": "http://10.9.9.21:11434"}
    assert records["admin_settings_put"] == []


@pytest.mark.parametrize("trigger,result", [("#save", "#msg"),
                                            ("#openai-endpoint-test", "#openai-endpoint-test-res")],
                         ids=["save", "connection-test"])
def test_openai_endpoint_azure_without_base_url_shows_error(page, web_base_url, trigger, result):
    """Azure を選んだまま接続先 URL が空だと、保存も接続テストも同じクロス検証で拒否される。"""
    records = _admin(page, web_base_url)

    page.locator("input[data-openai-endpoint-kind='azure']").check()
    page.locator(trigger).click()

    expect(page.locator(result)).to_contain_text("接続先 URL")
    if trigger == "#openai-endpoint-test":
        body = records["admin_openai_endpoint_test"][-1]
        assert body["openai_endpoint_kind"] == "azure"
        assert not body.get("openai_base_url")
        assert records["admin_settings_put"] == []


@pytest.mark.parametrize("own", [False, True], ids=["module-constant", "caller-dict"])
def test_openai_endpoint_save_does_not_mutate_source_system_settings(page, web_base_url, own):
    """PUT ハンドラの状態更新は元の dict（共有定数・呼び出し元所有）を書き換えない。"""
    source = _view() if own else SYSTEM_SETTINGS_VIEW
    before = copy.deepcopy(source)
    assert before["openai_endpoint"]["configured"]["kind"] is None
    install_api_mocks(page, **({"system_settings": source} if own else {}))
    goto_admin_settings(page, web_base_url)

    page.locator("input[data-openai-endpoint-kind='azure']").check()
    page.locator("#openai-endpoint-base-url").fill(
        "https://caller-dict-mutation-check.openai.azure.com" if own
        else "https://mutation-check.openai.azure.com")
    _save_ok(page)
    assert source == before, (
        "PUT ハンドラが呼び出し元所有の system_settings dict を直接書き換えた（deep-copy 漏れ）" if own
        else "PUT ハンドラがモジュール定数 SYSTEM_SETTINGS_VIEW を直接書き換えた（deep-copy 漏れの再発）")
