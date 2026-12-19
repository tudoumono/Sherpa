from __future__ import annotations

import json
import pytest
import mock_api
from mock_api import install_api_mocks
from _admin_page import goto_admin_settings
from _admin_settings import open_tab


# ===== 外部連携キー（管理画面・個人設定共通の発行モーダル） =====

def _ek_key_row(**overrides):
    row = {"id": 1, "key_prefix": "sk-ext-mock", "label": "既存キー", "created_by": "admin",
           "revoked_by": None, "allowed_worlds": None, "daily_quota": None, "owner_uid": None,
           "created_at": "2026-08-01T00:00:00+00:00", "revoked_at": None, "last_used_at": None,
           "expires_at": None, "call_count": 0}
    row.update(overrides)
    return row


def _ek_created(key, prefix, label, key_id=1):
    return json.dumps({"ok": True, "id": key_id, "key": key, "key_prefix": prefix, "label": label,
                       "created_at": "2026-08-25T00:00:00+00:00", "allowed_worlds": None,
                       "expires_at": None, "daily_quota": None})


class _Ek:
    """管理画面（admin）と個人設定（self）は同じ発行モーダルを持つ。差は API パスと記録キーだけ。"""

    def __init__(self, kind):
        self.admin = kind == "admin"
        self.path = "/ext/v1/admin/keys" if self.admin else "/ext/v1/keys"
        self.glob = "**/ext/v1/admin/keys" if self.admin else "**/ext/v1/keys"
        self.recover_glob = "**/ext/v1/admin/keys/recover" if self.admin else "**/ext/v1/keys/recover"
        self.create_rec = "ext_key_admin_create" if self.admin else "ext_key_self_create"
        self.put_rec = "admin_settings_put" if self.admin else "settings_put"
        self.held_key = "sk-ext-heldresp" if self.admin else "sk-ext-heldresp2"

    def start(self, page, web_base_url, route=None, recover=False):
        if self.admin:
            records = install_api_mocks(page)
        else:
            records = install_api_mocks(
                page, settings={**mock_api.SETTINGS_RESP, "user_api_keys_allowed": True})
        if route:
            page.route(self.glob, route)
            if recover:
                page.route(self.recover_glob, route)
        if self.admin:
            goto_admin_settings(page, web_base_url)
            open_tab(page, "extkeys")
        else:
            page.goto(f"{web_base_url}/integrations.html")
        return records

    def issue(self, page, label):
        page.locator("#ext-key-issue-open").click()
        page.locator('#key-select input[value="search"]').check()
        page.locator("#ek-label").fill(label)
        page.locator("#ek-modal-submit").click()


@pytest.fixture(name="ek", params=["admin", "self"])
def ek_fixture(request):
    return _Ek(request.param)


def _hold_post():
    pending = {}

    def hold(route):
        if route.request.method != "POST":
            route.fallback()
            return
        pending["route"] = route
    return pending, hold
