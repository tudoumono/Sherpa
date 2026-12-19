from __future__ import annotations

import json
import pytest
from mock_api import install_api_mocks
from _admin_page import goto_admin_settings
from _admin_settings import _admin, _dialogs, _last_put, _save_ok, _view, expect, open_tab
from _admin_keys import _Ek, _ek_created, _ek_key_row, _hold_post, ek_fixture  # noqa: F401


# ===== 外部連携タブ（利用者キー許可） =====

def test_user_api_keys_toggle_off_confirms_with_count_and_cancel_aborts(page, web_base_url):
    view = _view()
    view["ext_keys"]["user_api_keys_allowed"] = True
    view["ext_keys"]["self_issued_active_count"] = 4
    records = install_api_mocks(page, system_settings=view)
    dialogs = _dialogs(page, accept=False)
    goto_admin_settings(page, web_base_url)
    open_tab(page, "extkeys")

    expect(page.locator("#ext-keys-user-allowed")).to_be_checked()
    page.locator("#ext-keys-user-allowed").uncheck()
    page.locator("#save").click()

    expect(page.locator("#msg")).to_contain_text("保存を取り消しました")
    assert dialogs and "4 件" in dialogs[0] and "失効" in dialogs[0]
    expect(page.locator("#msg")).to_contain_text("保存を取り消しました")
    assert records["admin_settings_put"] == []


def test_user_api_keys_toggle_on_and_quota_default_save(page, web_base_url):
    view = _view()
    view["ext_keys"]["daily_quota_default"] = {"configured": 50, "effective": 50}
    records = _admin(page, web_base_url, tab="extkeys", system_settings=view)

    expect(page.locator("#ext-keys-user-allowed")).not_to_be_checked()
    expect(page.locator("#ext-keys-user-quota-default")).to_have_value("50")
    expect(page.locator("#ext-keys-user-quota-default-hint")).to_contain_text("この値で固定中")
    page.locator("#ext-keys-user-allowed").check()
    page.locator("#ext-keys-user-quota-default").fill("30")
    _save_ok(page)
    put = _last_put(records)
    assert put["user_api_keys_allowed"] is True
    assert put["user_api_keys_daily_quota_default"] == 30


def test_ext_key_copy_failure_shows_error_not_success(page, web_base_url):
    ek = _Ek("admin")
    ek.start(page, web_base_url)
    page.evaluate("""() => {
      Object.defineProperty(navigator, 'clipboard', {
        value: { writeText: () => Promise.reject(new Error('denied')) }, configurable: true });
      document.execCommand = () => false;
    }""")

    ek.issue(page, "コピー失敗テスト")
    expect(page.locator("#ek-reveal")).to_be_visible()
    page.locator("#ek-copy").click()
    expect(page.locator("#ek-copy-res")).to_have_text("✗ コピーできませんでした（選択してコピーしてください）")


def test_ext_key_list_renders_columns(page, web_base_url):
    """一覧（ラベル・prefix・world スコープ・呼び出し数・状態）が描画される。"""
    ek_calls = {"list": 0}

    def handler(route):
        if route.request.method == "GET" and route.request.url.endswith("/ext/v1/admin/keys"):
            ek_calls["list"] += 1
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"keys": [
                _ek_key_row(id=1, label="Dify連携", key_prefix="sk-ext-abc1", allowed_worlds=["test"],
                            call_count=42, last_used_at="2026-08-20T09:00:00+00:00"),
                _ek_key_row(id=2, label="失効済みキー", key_prefix="sk-ext-old1",
                            revoked_at="2026-08-10T00:00:00+00:00", revoked_by="admin"),
            ]}))
            return
        route.fallback()
    _Ek("admin").start(page, web_base_url, route=handler)

    for text in ("Dify連携", "sk-ext-abc1", "test", "42", "失効済みキー", "失効済み"):
        expect(page.locator("#ext-keys-list")).to_contain_text(text)
    assert ek_calls["list"] >= 1


@pytest.mark.parametrize("kind,key_id,label,revoke_btn", [
    ("admin", 7, "削除対象", "[data-ek-revoke='7']"), ("self", 3, "自分のキー", "[data-ek-revoke='3']")])
def test_ext_key_revoke_asks_confirm_and_calls_delete(page, web_base_url, kind, key_id, label, revoke_btn):
    ek = _Ek(kind)

    def handler(route):
        if route.request.method == "GET" and route.request.url.endswith(ek.path):
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"keys": [
                _ek_key_row(id=key_id, label=label, key_prefix="sk-ext-mine",
                            created_by="u1", owner_uid="u1", call_count=1)]}))
            return
        route.fallback()
    dialogs = _dialogs(page, accept=True)
    records = ek.start(page, web_base_url, route=handler)

    expect(page.locator("#ext-keys-list")).to_contain_text(label)
    page.locator(revoke_btn).click()

    assert dialogs and label in dialogs[0]
    assert records["ext_key_admin_revoke" if ek.admin else "ext_key_self_revoke"] == [key_id]


def test_ext_key_modal_inert_blocks_background_keyboard_interaction(page, web_base_url, ek):
    """モーダル中は背後（.wrap）が inert になり、Tab でも背後へフォーカスが移らない（aria-modal 宣言つき）。"""
    ek.start(page, web_base_url)

    expect(page.locator("#ek-overlay .modal[role='dialog']")).to_have_attribute("aria-modal", "true")
    page.locator("#ext-key-issue-open").click()
    expect(page.locator("#ek-overlay")).to_have_class("overlay open")
    expect(page.locator(".wrap")).to_have_attribute("inert", "")

    for _ in range(15):
        page.keyboard.press("Tab")
    focused_in_modal = page.evaluate(
        "document.activeElement && !!document.activeElement.closest('#ek-overlay')")
    assert focused_in_modal, "Tab移動でフォーカスがモーダルの外（inert な背後）へ出た"

    page.locator("#ek-modal-close").click()
    expect(page.locator(".wrap")).not_to_have_attribute("inert", "")


def test_ctrl_s_during_key_modal_does_not_save_and_is_default_prevented(page, web_base_url, ek):
    """キー発行モーダルが開いている間（入力中・応答待ち・キー表示中）は Ctrl+S で PUT しない
    （既定動作は実際に preventDefault される）。閉じれば通常どおり保存できる。"""
    pending, hold = _hold_post()
    records = ek.start(page, web_base_url)

    page.locator("#ext-key-issue-open").click()
    default_prevented = page.evaluate("""() => {
      const ev = new KeyboardEvent('keydown', {
        key: 's', ctrlKey: true, cancelable: true, bubbles: true });
      document.dispatchEvent(ev);
      return ev.defaultPrevented;
    }""")
    assert default_prevented is True
    page.keyboard.press("Control+s")
    page.wait_for_timeout(50)
    assert len(records[ek.put_rec]) == 0

    page.route(ek.glob, hold)
    page.locator('#key-select input[value="search"]').check()
    page.locator("#ek-label").fill("ctrls候補")
    page.locator("#ek-modal-submit").click()
    expect(page.locator("#ek-modal-submit")).to_be_disabled()
    page.keyboard.press("Control+s")
    page.wait_for_timeout(50)
    assert len(records[ek.put_rec]) == 0

    pending["route"].fulfill(status=200, content_type="application/json",
                             body=_ek_created("sk-ext-mockctrls", "sk-ext-mockct", "ctrls候補"))
    expect(page.locator("#ek-reveal-key")).to_contain_text("sk-ext-mockctrls")
    page.keyboard.press("Control+s")
    page.wait_for_timeout(50)
    assert len(records[ek.put_rec]) == 0

    page.locator("#ek-modal-close").click()
    page.keyboard.press("Control+s")
    page.wait_for_timeout(50)
    assert len(records[ek.put_rec]) == (1 if ek.admin else 0)


def test_ext_key_focus_moves_to_copy_on_success_and_back_to_opener_on_close(page, web_base_url, ek):
    ek.start(page, web_base_url)

    open_btn = page.locator("#ext-key-issue-open")
    ek.issue(page, "フォーカステスト")
    expect(page.locator("#ek-copy")).to_be_focused()

    page.locator("#ek-modal-close").click()
    expect(open_btn).to_be_focused()


def test_ext_key_expires_date_is_inclusive_and_min_blocks_past(page, web_base_url, ek):
    """日付は選択日を含めて有効（翌日0時 JST に失効）へ変換して送る。min 属性は当日。手入力の過去日は
    送信前のクライアント検査が POST 自体を止める。日付は実行日からの相対で導出する。"""
    from datetime import datetime, timedelta, timezone

    records = ek.start(page, web_base_url)

    # ブラウザは JST 固定（conftest）。Python 側もホスト TZ に関わらず UTC+9 で「今日」を求める。
    today = (datetime.now(timezone.utc) + timedelta(hours=9)).date()
    future = today + timedelta(days=7)
    past = today - timedelta(days=1)

    page.locator("#ext-key-issue-open").click()
    assert page.locator("#ek-expires").get_attribute("min") == today.isoformat()

    page.locator('#key-select input[value="search"]').check()
    page.locator("#ek-label").fill("期限つきキー")
    page.locator("#ek-expires").fill(past.isoformat())
    before_creates = len(records[ek.create_rec])
    page.locator("#ek-modal-submit").click()
    expect(page.locator("#ek-issue-err")).to_contain_text("今日以降")
    assert len(records[ek.create_rec]) == before_creates

    page.locator("#ek-expires").fill(future.isoformat())
    page.locator("#ek-modal-submit").click()
    expect(page.locator("#ek-reveal-key")).to_contain_text("sk-ext-mock")
    assert records[ek.create_rec][-1]["expires_at"] == f"{future.isoformat()}T15:00:00.000Z"


@pytest.mark.parametrize("prefix,is_self", [("/ext/v1/admin/keys", False), ("/ext/v1/keys", True)],
                         ids=["admin", "self"])
def test_ext_key_mock_case_insensitive_full_contract(page, web_base_url, prefix, is_self):
    """モックの client_op_id 大小文字非区別契約: 大文字で発行→応答は小文字の正準形、大小文字違いの再発行は
    409、異なる表記での回復照会は一致する。"""
    _Ek("self" if is_self else "admin").start(page, web_base_url)

    result = page.evaluate("""async (prefix) => {
      const post = (body) => fetch(prefix, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(body),
      }).then(async (r) => ({ status: r.status, body: await r.json() }));

      const opId = crypto.randomUUID();
      const created = await post({ permissions: ['search'], label: 'case-full', client_op_id: opId.toUpperCase() });
      const reissue = await post({ permissions: ['search'], label: 'case-full-2', client_op_id: opId.toLowerCase() });
      const recovered = await fetch(prefix + '/recover', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ client_op_id: opId.toUpperCase() }),
      }).then((r) => r.json());

      return { opId, created, reissue, recovered };
    }""", prefix)

    assert result["created"]["status"] == 200, result["created"]
    assert result["created"]["body"]["client_op_id"] == result["opId"].lower()
    assert result["reissue"]["status"] == 409, result["reissue"]
    assert result["recovered"]["found"] is True
    assert result["recovered"]["id"] == result["created"]["body"]["id"]


def test_ext_key_permissions_required_and_limited(page, web_base_url):
    ek = _Ek("self")
    records = ek.start(page, web_base_url)
    page.locator("#ext-key-issue-open").click()
    expect(page.locator("#key-select :checked")).to_have_count(0)
    expect(page.locator("#key-select input:disabled")).to_have_count(3)
    page.locator("#ek-label").fill("連携")
    page.locator("#ek-modal-submit").click()
    expect(page.locator("#ek-issue-err")).to_contain_text("1つ以上")
    assert not records[ek.create_rec]


def test_ext_key_filter_sort_rotate_across_pages(page, web_base_url):
    def handle(route):
        if route.request.method == "GET":
            rows = [_ek_key_row(id=i, label=f"連携{i}", created_by=f"user{i}",
                                permissions=["search"], revision=3, can_rotate=True, call_count=i)
                    for i in range(1, 13)]
            route.fulfill(json={"keys": rows})
        else:
            route.fallback()

    def rotate(route):
        assert route.request.post_data_json["revision"] == 3
        route.fulfill(json={"key": "mock-rotated"})

    _Ek("admin").start(page, web_base_url, route=handle)
    page.route("**/ext/v1/admin/keys/12/rotate", rotate)
    page.locator("#key-next").click()
    expect(page.locator("#key-results tbody tr")).to_have_count(2)
    page.locator('[data-sort="call_count"]').click()
    page.locator('[data-sort="call_count"]').click()
    expect(page.locator("#key-results tbody tr").first).to_contain_text("連携12")
    page.locator("#key-query").fill("ＵＳＥＲ１２")
    expect(page.locator("#key-results tbody tr")).to_have_count(1)
    _dialogs(page, accept=True)
    page.locator('[data-rotate="12"]').click()
    expect(page.locator("#ek-reveal-key")).to_have_text("mock-rotated")
    page.locator("#ek-modal-close").click()
    expect(page.locator("#ek-reveal-key")).to_have_text("")
    expect(page.locator("#key-query")).to_have_value("ＵＳＥＲ１２")
    page.locator('[data-rotate="12"]').click()
    expect(page.locator("#ek-reveal-key")).to_have_text("mock-rotated")


def test_ext_key_migration_filters_all_pages_and_confirms_one_key(page, web_base_url):
    migrated = []

    def handle(route):
        rows = [_ek_key_row(id=i, permissions=["doc"]) for i in range(1, 12)]
        rows.append(_ek_key_row(id=12, owner_uid="member", revision=0, permissions=["search"] if migrated else None))
        route.fulfill(json={"keys": rows, "user_api_keys_permissions": ["search"]})

    def migrate(route):
        migrated.append(route.request.post_data_json)
        route.fulfill(json={"ok": True})

    _Ek("admin").start(page, web_base_url, route=handle)
    page.route("**/ext/v1/admin/keys/12/migrate", migrate)
    page.locator("#migration-only").check()
    expect(page.locator("#key-results tbody tr")).to_have_count(1)
    page.locator('[data-migrate="12"]').click()
    expect(page.locator("#migration-options input:disabled")).to_have_count(3)
    page.locator('#migration-options input[value="search"]').check()
    _dialogs(page, accept=True)
    page.locator(".key-migration .btn-primary").click()
    expect(page.locator("#migration-only")).to_have_count(0)
    assert migrated == [{"revision": 0, "permissions": ["search"]}]


def test_ext_key_migration_webhook_only(page, web_base_url):
    requests = []

    def handle(route):
        route.fulfill(json={"keys": [_ek_key_row(webhook=True, revision=0, permissions=[] if requests else None)]})

    def migrate(route):
        requests.append(route.request.post_data_json)
        route.fulfill(json={"ok": True})

    _Ek("admin").start(page, web_base_url, route=handle)
    page.route("**/ext/v1/admin/keys/1/migrate", migrate)
    page.locator('[data-migrate="1"]').click()
    expect(page.locator(".key-migration .btn-primary")).to_be_disabled()
    page.locator("#migration-notify").check()
    _dialogs(page, accept=True)
    page.locator(".key-migration .btn-primary").click()
    expect(page.locator("#key-results")).to_contain_text("権限なし")
    expect(page.locator("#migration-only")).to_have_count(0)
    assert requests == [{"revision": 0, "permissions": [], "webhook_only": True}]
