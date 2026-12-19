"""システム管理画面（admin-settings.html）の e2e。

- 保存は触った項目だけを PUT /admin/settings に載せる（未操作・元に戻した項目は送らない）。
- タブ単位の「既定に戻す」は欄を既定の値にするだけで PUT を送らず、保存で確定する（固定中の項目だけ null を送る）。
  他タブの未保存編集は消さない。
- 書込専用のキー欄は値を画面に出さず、削除は専用操作だけで行う。
- 非 admin はアクセス拒否・ナビに「システム管理」が出ない。
- 外部連携キー発行モーダル（管理画面・個人設定共通）は応答待ちの間閉じられず、曖昧な失敗は回復導線へ回す。
"""
from __future__ import annotations

import json
import re
from mock_api import SYSTEM_SETTINGS_VIEW, install_api_mocks
from _admin_page import goto_admin_settings


_LO_AVAIL = {"available": True, "version": "LibreOffice 7.5"}
_LEGACY_BASE = {"configured": None, "effective": "none", "default": "none"}
EMBED_SEL = "select.mc-default[data-provider='openai'][data-usage='embed']"
OPENAI_CHAT_SEL = "select.mc-default[data-provider='openai'][data-usage='chat']"
OLLAMA_CHAT_SEL = "select.mc-default[data-provider='ollama'][data-usage='chat']"
ARM_PDF = "#arms-list input[data-arm='pdf_text']"
AZURE_URL = "https://myres.openai.azure.com/openai/v1"
CHANGED = re.compile(r"\bcfg-changed\b")


def expect(*args):
    from playwright.sync_api import expect as _expect
    return _expect(*args)


def open_tab(page, key):
    """既定表示（"provider"）以外の要素は、操作前にそのタブを開く（可視でないと操作できない）。"""
    page.locator(f'.tab-btn[data-tab="{key}"]').click()


def open_advanced(page, tab_panel_id):
    page.locator(f'#{tab_panel_id} details.adv summary').click()


def _view():
    return json.loads(json.dumps(SYSTEM_SETTINGS_VIEW))


def _azure_view():
    view = _view()
    view["openai_endpoint"]["configured"] = {
        "kind": "azure", "base_url": AZURE_URL, "auth_header": "bearer", "api_version": None}
    view["openai_endpoint"]["effective"] = {
        "kind": "azure", "base_url": AZURE_URL, "auth_header": "bearer", "api_version": ""}
    return view


def _azure_kind_only_view():
    view = _view()
    view["openai_endpoint"]["configured"]["kind"] = "azure"
    view["openai_endpoint"]["effective"]["kind"] = "azure"
    return view


def _admin(page, web_base_url, tab=None, adv=False, url="/admin-settings.html", wait_loaded=True, **kw):
    records = install_api_mocks(page, **kw)
    if url == "/admin-settings.html" and wait_loaded:
        goto_admin_settings(page, web_base_url)
    else:
        page.goto(f"{web_base_url}{url}")
    if tab:
        open_tab(page, tab)
        if adv:
            open_advanced(page, f"tabpanel-{tab}")
    return records


def _save_ok(page):
    page.locator("#save").click()
    expect(page.locator("#msg")).to_contain_text("保存しました")


def _last_put(records):
    return records["admin_settings_put"][-1]


def _dialogs(page, accept):
    messages = []
    page.on("dialog", lambda d: (messages.append(d.message), d.accept() if accept else d.dismiss()))
    return messages


def _hold_first_put(page):
    held = {}

    def hold(route):
        if route.request.method != "PUT" or "route" in held:
            route.fallback()
            return
        held["route"] = route
    page.route("**/admin/settings", hold)
    return held


def _ollama_chat_view():
    view = _view()
    view["model_catalog"]["effective"]["ollama"]["chat"] = {
        "allowed": ["qwen2.5", "llama3.1"], "default": "qwen2.5"}
    return view
