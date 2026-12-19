"""旧設定ページの転送と個人メニュー。"""
from __future__ import annotations

import pytest

import mock_api
from mock_api import install_api_mocks


@pytest.mark.parametrize("allowed", [False, True])
def test_settings_redirect_and_integration_visibility(page, web_base_url, allowed):
    from playwright.sync_api import expect

    install_api_mocks(page, settings={**mock_api.SETTINGS_RESP, "user_api_keys_allowed": allowed})
    page.goto(f"{web_base_url}/settings.html")
    expect(page).to_have_url(f"{web_base_url}/home.html")
    expect(page.locator('a[href="settings.html"]')).to_have_count(0)
    page.locator("#topbar-user").click()
    link = page.locator("#um-integrations")
    expect(link).to_have_attribute("href", "integrations.html")
    if allowed:
        expect(link).to_be_visible()
    else:
        expect(link).to_be_hidden()


def test_recompute_construct_id_rejects_falsy_non_string_codex_model_provider():
    """mock の `_recompute_construct_id` は codex_model_provider が文字列以外の falsy（False/0/{}/[]）
    のとき「未設定」に丸めず、実サーバと同じ "codex_invalid" を返す。None・空文字は既定の openai。"""
    for bad in (False, 0, {}, []):
        resp = {"agent": "codex", "codex_model_provider": bad, "constructs_available": []}
        assert mock_api._recompute_construct_id(resp) == "codex_invalid", bad
    for ok in (None, ""):
        resp = {"agent": "codex", "codex_model_provider": ok, "constructs_available": []}
        assert mock_api._recompute_construct_id(resp) == "codex_openai", ok


def test_settings_put_rejects_falsy_non_string_codex_model_provider(page, web_base_url):
    """PUT /settings の codex_model_provider は False/0/{}/[] を truthiness だけで見ると allowlist を
    すり抜ける——実サーバは型検証で 422 にする（mock が同じ結果になることを固定する）。"""
    install_api_mocks(page)
    page.goto(f"{web_base_url}/home.html")
    for bad in (False, 0, {}, []):
        status = page.evaluate(
            """(body) => fetch('/settings', {method: 'PUT',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify(body)}).then((r) => r.status)""",
            {"codex_model_provider": bad},
        )
        assert status == 422, f"{bad!r} が拒否されなかった"
