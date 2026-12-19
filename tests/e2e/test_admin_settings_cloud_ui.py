from __future__ import annotations

import json
import pytest
from mock_api import install_api_mocks
from _admin_page import goto_admin_settings
from _admin_settings import (
    _admin, _dialogs, _hold_first_put, _last_put, _save_ok, _view, expect, open_advanced, open_tab,
)


# ===== クラウド AI プロバイダの中央設定 =====

def test_cloud_provider_renders_defaults(page, web_base_url):
    """既定は OpenAI・キー未設定・個人キー許可 OFF・接続先は本家で詳細欄は隠れる。選べるクラウド AI が
    1 つで保存値が未設定なら、ラジオは出さない。"""
    _admin(page, web_base_url)

    expect(page.locator("input[data-cloud-provider]")).to_have_count(0)
    expect(page.locator("#cloud-provider-radios")).to_be_empty()
    expect(page.locator("#cloud-key-label")).to_contain_text("OpenAI")
    expect(page.locator("#cloud-key")).to_have_value("")
    expect(page.locator("#cloud-key")).to_have_attribute("placeholder", "未設定")
    expect(page.locator("#cloud-key-clear")).to_be_disabled()
    expect(page.locator("#personal-keys-allowed")).to_have_count(0)
    expect(page.locator("#cloud-status")).to_contain_text("クラウド AI: OpenAI")
    expect(page.locator("#cloud-status")).not_to_contain_text("現在選択中")
    expect(page.locator("#cloud-status")).to_contain_text("中央設定のみ")
    expect(page.locator("#cloud-ollama-url")).to_have_value("http://localhost:11434")
    expect(page.locator("#cloud-retired-warn")).to_be_hidden()
    expect(page.locator("input[data-openai-endpoint-kind='openai']")).to_be_checked()
    expect(page.locator("#openai-endpoint-fields")).to_be_hidden()


def test_cloud_provider_save_sends_only_touched_fields(page, web_base_url):
    records = _admin(page, web_base_url)

    page.locator("#cloud-key").fill("openai-secret-key")
    _save_ok(page)
    put = _last_put(records)
    assert put["openai_api_key"] == "openai-secret-key"
    assert "personal_api_keys_allowed" not in put
    assert "arms_enabled" not in put and "legacy_backend" not in put
    assert "cloud_provider" not in put   # ラジオに触れていない保存で選択を作らない


@pytest.mark.parametrize("raw", [" OpenAI ", "openai"], ids=["padded-case", "plain"])
def test_cloud_provider_radios_hidden_when_saved_value_is_openai(page, web_base_url, raw):
    """保存値が openai（前後の空白・大文字小文字は無視）なら、選択肢が 1 つのラジオは出さず、
    保存でも cloud_provider を送らない。"""
    view = _view()
    view["cloud"]["provider_raw"] = raw
    records = _admin(page, web_base_url, system_settings=view)

    expect(page.locator("input[data-cloud-provider]")).to_have_count(0)
    page.locator("#cloud-key").fill("openai-secret-key")
    _save_ok(page)
    assert "cloud_provider" not in _last_put(records)


def test_openai_endpoint_comes_before_key_field(page, web_base_url):
    """「OpenAI の接続先」はカード先頭（説明文の直後・API キー欄の前）にある。"""
    _admin(page, web_base_url)

    order = page.evaluate("""() => {
      const pos = (id) => document.getElementById(id).getBoundingClientRect().top;
      return [pos('openai-endpoint-block'), pos('cloud-key-block')];
    }""")
    assert order[0] < order[1]


def test_cloud_provider_explicit_click_on_invalid_saved_value_saves_raw_value(page, web_base_url):
    """廃止済み・不正な保存値のときだけラジオを出す。openai を明示クリックして保存すると、
    値が変わらなくても cloud_provider を送る（選び直しが保存対象から漏れない）。"""
    view = _view()
    view["cloud"]["provider"] = "openai"
    view["cloud"]["provider_raw"] = "not-a-real-provider"
    records = _admin(page, web_base_url, system_settings=view)

    page.locator("input[data-cloud-provider='openai']").click()
    page.locator("#cloud-key").fill("openai-secret-key")
    _save_ok(page)
    put = _last_put(records)
    assert put["cloud_provider"] == "openai"
    assert put["openai_api_key"] == "openai-secret-key"


@pytest.mark.parametrize("in_use", [3, 2, 0])
def test_legacy_personal_keys_cannot_be_deleted_by_admin_settings(page, web_base_url, in_use):
    view = _view()
    view["cloud"]["personal_api_keys_allowed"] = True
    view["cloud"]["personal_keys_in_use_count"] = in_use
    records = _admin(page, web_base_url, system_settings=view)
    dialogs = _dialogs(page, False)
    expect(page.locator("#personal-keys-allowed")).to_have_count(0)
    page.locator("#cloud-ollama-url").fill("http://localhost:11437")
    _save_ok(page)
    assert "personal_api_keys_allowed" not in _last_put(records)
    assert dialogs == []


def test_cloud_key_shown_as_placeholder_and_cleared_only_by_dedicated_action(page, web_base_url):
    """設定済みキーは値を返さずプレースホルダで示す。空欄保存では変更されず、削除は確認を経る専用操作だけ
    （棄却すると何も送らず、成功後はボタンが再び disabled になる）。"""
    view = _view()
    view["cloud"]["openai_key_set"] = True
    records = _admin(page, web_base_url, system_settings=view)

    expect(page.locator("#cloud-key")).to_have_value("")
    expect(page.locator("#cloud-key")).to_have_attribute("placeholder", "設定済み（変更する場合のみ入力）")
    expect(page.locator("#cloud-key-clear")).to_be_enabled()
    _save_ok(page)
    assert "openai_api_key" not in _last_put(records)

    page.locator("#cloud-key-clear").click()   # 未登録＝既定で自動棄却
    expect(page.locator("#cloud-key-clear-res")).to_have_text("")
    assert len(records["admin_settings_put"]) == 1
    expect(page.locator("#cloud-key")).to_have_attribute("placeholder", "設定済み（変更する場合のみ入力）")

    page.once("dialog", lambda d: d.accept())
    page.locator("#cloud-key-clear").click()
    expect(page.locator("#cloud-key-clear-res")).to_contain_text("削除しました")
    assert _last_put(records) == {"openai_api_key": ""}
    expect(page.locator("#cloud-key")).to_have_attribute("placeholder", "未設定")
    expect(page.locator("#cloud-key-clear")).to_be_disabled()


def test_cloud_key_clear_preserves_unsaved_edits_dot_and_updates_vlm_warning(page, web_base_url):
    """キー削除は変わったキー欄の表示とキー有無に依存する案内（視覚読み取りの警告）だけを更新し、
    同タブの他の未保存編集・未保存丸印を無言で巻き戻さない。"""
    view = _view()
    view["cloud"]["openai_key_set"] = True
    view["cloud"]["personal_api_keys_allowed"] = False
    view["vlm"]["openai_key_present"] = True
    view["vlm"]["effective"]["provider"] = "openai"
    records = _admin(page, web_base_url, system_settings=view)
    open_tab(page, "ingest")
    open_advanced(page, "tabpanel-ingest")
    expect(page.locator("#vlm-key-missing")).to_be_hidden()
    open_tab(page, "provider")

    page.locator("#cloud-ollama-url").fill("http://localhost:11437")
    expect(page.locator("#tab-dot-provider")).to_be_visible()
    page.once("dialog", lambda d: d.accept())
    page.locator("#cloud-key-clear").click()
    expect(page.locator("#cloud-key-clear-res")).to_contain_text("削除しました")

    expect(page.locator("#cloud-key")).to_have_attribute("placeholder", "未設定")
    expect(page.locator("#cloud-ollama-url")).to_have_value("http://localhost:11437")
    expect(page.locator("#tab-dot-provider")).to_be_visible()
    assert _last_put(records) == {"openai_api_key": ""}   # 無関係な項目を巻き込まない

    open_tab(page, "ingest")
    expect(page.locator("#vlm-key-missing")).to_be_visible()
    expect(page.locator("#vlm-key-missing")).to_contain_text("「プロバイダ＋接続先」タブ")


def _start_pending_key_clear(page, web_base_url):
    view = _view()
    view["cloud"]["openai_key_set"] = True
    install_api_mocks(page, system_settings=view)
    held = _hold_first_put(page)
    goto_admin_settings(page, web_base_url)
    page.once("dialog", lambda d: d.accept())
    page.locator("#cloud-key-clear").click()   # 最初の PUT（削除）は保留のまま
    expect(page.locator("#cloud-key-clear-res")).to_contain_text("削除しています")
    return view, held


def test_cloud_key_typed_after_clear_started_is_not_wiped_by_stale_response(page, web_base_url):
    """削除待ち中に同じ欄へ新しいキーを入力し始めると、後から届く削除応答は入力を消さず、
    入力時点で「削除しています...」の残留表示も消える。"""
    view, held = _start_pending_key_clear(page, web_base_url)

    page.locator("#cloud-key").fill("sk-typed-after-clear-started")
    expect(page.locator("#cloud-key-clear-res")).to_have_text("")

    cleared = json.loads(json.dumps(view))
    cleared["cloud"]["openai_key_set"] = False
    held["route"].fulfill(status=200, content_type="application/json",
                          body=json.dumps(cleared, ensure_ascii=False))
    page.wait_for_timeout(200)

    expect(page.locator("#cloud-key")).to_have_value("sk-typed-after-clear-started")
    expect(page.locator("#cloud-key-clear-res")).not_to_contain_text("削除しました")


def test_cloud_key_clear_pending_message_cleared_after_save(page, web_base_url):
    _start_pending_key_clear(page, web_base_url)

    page.locator("#cloud-key").fill("sk-saved-after-clear-started")
    _save_ok(page)
    expect(page.locator("#cloud-key-clear-res")).to_have_text("")
