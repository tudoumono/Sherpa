from __future__ import annotations

import json
import pytest
from _admin_settings import expect
from _admin_keys import _Ek, _ek_created, _ek_key_row, _hold_post, ek_fixture  # noqa: F401


def test_ext_key_issue_shows_plain_key_once(page, web_base_url, ek):
    """発行直後だけプレーンキーを表示し、閉じた後は DOM に残さない。一覧には反映される。"""
    records = ek.start(page, web_base_url)

    page.locator("#ext-key-issue-open").click()
    expect(page.locator("#ek-overlay")).to_have_class("overlay open")
    label = "新しい連携キー" if ek.admin else "私の連携キー"
    page.locator('#key-select input[value="search"]').check()
    page.locator("#ek-label").fill(label)
    page.locator("#ek-quota").fill("100")
    page.locator("#ek-modal-submit").click()

    expect(page.locator("#ek-reveal")).to_be_visible()
    expect(page.locator("#ek-reveal-key")).to_contain_text("sk-ext-mock")
    expect(page.locator("#ek-issue-form")).to_be_hidden()
    assert records[ek.create_rec][-1]["permissions"] == ["search"]
    assert records[ek.create_rec][-1]["label"] == label
    assert records[ek.create_rec][-1]["daily_quota"] == 100

    page.locator("#ek-modal-close").click()
    expect(page.locator("#ext-keys-list")).to_contain_text(label)
    expect(page.locator("#ek-reveal-key")).to_have_text("")


def test_ext_key_modal_cannot_close_while_issuing(page, web_base_url, ek):
    """応答待ちの間は ✕・キャンセルでも閉じられない（見せる前に閉じて有効キーだけ残る事故を防ぐ）。"""
    pending, hold = _hold_post()
    ek.start(page, web_base_url, route=hold)

    ek.issue(page, "保留中キー")
    expect(page.locator("#ek-modal-submit")).to_be_disabled()

    page.locator("#ek-modal-close").click()
    expect(page.locator("#ek-overlay")).to_have_class("overlay open")
    page.locator("#ek-modal-cancel").click()
    expect(page.locator("#ek-overlay")).to_have_class("overlay open")

    pending["route"].fulfill(status=200, content_type="application/json",
                             body=_ek_created(ek.held_key, "sk-ext-hel", "保留中キー", 99))
    expect(page.locator("#ek-reveal-key")).to_contain_text(ek.held_key)
    page.locator("#ek-modal-close").click()
    expect(page.locator("#ek-overlay")).not_to_have_class("overlay open")
    expect(page.locator("#ek-reveal-key")).to_have_text("")


def test_ext_key_concurrent_close_reissue_survives_slow_list_refresh(page, web_base_url, ek):
    """1本目発行直後の一覧再取得が遅れる間に2本目が先に新しい一覧を描画したら、後から届く古い世代の
    一覧応答で巻き戻さない（世代番号ガード）。"""
    get_calls = {"n": 0}
    held = {}

    def handler(route):
        if route.request.method == "GET":
            get_calls["n"] += 1
            if get_calls["n"] == 2:
                held["route"] = route   # 1本目発行成功直後の一覧取得だけ保留する
                return
        route.fallback()
    records = ek.start(page, web_base_url, route=handler)

    ek.issue(page, "1本目")
    expect(page.locator("#ek-reveal-key")).to_contain_text("sk-ext-mock")
    page.locator("#ek-modal-close").click()
    ek.issue(page, "2本目")
    expect(page.locator("#ek-reveal-key")).to_contain_text("sk-ext-mock")
    expect(page.locator("#ext-keys-list")).to_contain_text("2本目")
    expect(page.locator("#ext-keys-list")).to_contain_text("1本目")

    assert "route" in held
    held["route"].fulfill(status=200, content_type="application/json", body=json.dumps(
        {"keys": [_ek_key_row(id=1, key_prefix="sk-ext-mock0001", label="1本目")]}))
    page.wait_for_timeout(50)
    expect(page.locator("#ext-keys-list")).to_contain_text("2本目")
    expect(page.locator("#ext-keys-list")).to_contain_text("1本目")
    expect(page.locator("#ek-reveal-key")).to_contain_text("sk-ext-mock")
    expect(page.locator("#ek-modal-submit")).to_be_hidden()
    expect(page.locator("#ek-issue-err")).to_have_text("")
    assert len(records[ek.create_rec]) == 2


_RECOVER_NOT_FOUND = {"found": False, "id": None, "revoked_at": None}
_ISSUE_ERR_FORMS = [
    # kind, POST の振る舞い, 回復応答, 仮想時間の進め方, 期待表示, 出てはいけない表示, ラベル
    ("admin", "hang", {"found": True, "id": 55, "revoked_at": "2026-08-25T00:00:00+00:00"},
     [31000], "失効しました", None, "孤児化候補"),
    ("self", "hang", {"found": True, "id": 66, "revoked_at": "2026-08-25T00:00:00+00:00"},
     [31000], "失効しました", None, "孤児化候補"),
    ("admin", "hang", _RECOVER_NOT_FOUND, [31000, 2000, 2000], "失敗した可能性", "失効しました",
     "届いていない候補"),
    ("self", "hang", _RECOVER_NOT_FOUND, [31000, 2000, 2000], "失敗した可能性", "失効しました",
     "届いていない候補"),
    ("admin", "hang", {"found": "yes"}, [31000, 2000, 2000], "確認できませんでした", "失効しました",
     "型崩れ候補"),
    ("self", "hang", {"found": "yes"}, [31000, 2000, 2000], "確認できませんでした", "失効しました",
     "型崩れ候補"),
    ("admin", "html502", _RECOVER_NOT_FOUND, [2000, 2000], "失敗した可能性", "エラー (502)", "502候補"),
    ("admin", "abort", _RECOVER_NOT_FOUND, [2000, 2000], "失敗した可能性", None, "通信断候補"),
]


@pytest.mark.parametrize("kind,post_mode,recover_body,clock_steps,shown,not_shown,label", _ISSUE_ERR_FORMS,
                         ids=["admin-recovered", "self-recovered", "admin-no-match", "self-no-match",
                              "admin-malformed", "self-malformed", "admin-502-html", "admin-abort"])
def test_ext_key_issue_ambiguous_failure_goes_through_recovery(page, web_base_url, kind, post_mode,
                                                               recover_body, clock_steps, shown, not_shown,
                                                               label):
    """発行 POST が応答しない・本文が JSON でない 5xx・通信断はどれも「曖昧な失敗」として回復専用
    エンドポイントへ client_op_id を渡して照合する。失効を確認できたときだけその旨を出し、確認できない・
    型崩れ・該当なしは成功に見せず失敗として確定し、いずれもボタンが復帰する。"""
    ek = _Ek(kind)
    captured = {}

    def handler(route):
        url = route.request.url
        if route.request.method == "POST" and url.endswith(ek.path):
            if post_mode == "hang":
                captured["body"] = json.loads(route.request.post_data)
                return
            if post_mode == "html502":
                route.fulfill(status=502, content_type="text/html",
                              body="<html><body>Bad Gateway</body></html>")
                return
            route.abort("connectionreset")
            return
        if route.request.method == "POST" and url.endswith(ek.path + "/recover"):
            if recover_body.get("found") is True:
                req = json.loads(route.request.post_data)
                if req.get("client_op_id") != captured.get("body", {}).get("client_op_id"):
                    route.fallback()
                    return
            route.fulfill(status=200, content_type="application/json", body=json.dumps(recover_body))
            return
        route.fallback()

    ek.start(page, web_base_url, route=handler, recover=True)
    page.clock.install()
    ek.issue(page, label)
    if post_mode == "hang":
        expect(page.locator("#ek-modal-submit")).to_be_disabled()
    for step in clock_steps:
        page.clock.fast_forward(step)

    expect(page.locator("#ek-issue-err")).to_contain_text(shown)
    if not_shown:
        expect(page.locator("#ek-issue-err")).not_to_contain_text(not_shown)
    expect(page.locator("#ek-modal-submit")).to_be_enabled()
    if recover_body.get("found") is True:
        page.locator("#ek-modal-close").click()   # issuing の永久ロックが解消され、閉じる操作も効く
        expect(page.locator("#ek-overlay")).not_to_have_class("overlay open")


def test_ext_key_issue_body_stall_after_headers_treated_as_ambiguous(page, web_base_url):
    """ヘッダは届くが本文の読み取りだけが詰まる場合も、締切が効いて曖昧な結果として回復導線へ入る。"""
    ek = _Ek("admin")
    ek.start(page, web_base_url)
    page.evaluate("""() => {
      const orig = Response.prototype.json;
      Response.prototype.json = function () {
        if (this.url && this.url.includes('/ext/v1/admin/keys') && !this.url.includes('recover')) {
          return new Promise(() => {});
        }
        return orig.call(this);
      };
    }""")
    page.clock.install()

    ek.issue(page, "stall候補")
    expect(page.locator("#ek-modal-submit")).to_be_disabled()
    page.clock.fast_forward(31000)
    expect(page.locator("#ek-issue-err")).to_contain_text("失効しました")
    expect(page.locator("#ek-modal-submit")).to_be_enabled()


def test_ext_key_issue_valid_json_4xx_is_confirmed_error_not_ambiguous(page, web_base_url):
    """妥当な JSON を持つ非 2xx は確定的なエラーとしてそのまま表示し、回復導線には入らない。"""
    def handler(route):
        if route.request.method == "POST" and route.request.url.endswith("/ext/v1/admin/keys"):
            route.fulfill(status=422, content_type="application/json",
                          body=json.dumps({"detail": "許可されていない world です"}))
            return
        route.fallback()
    _Ek("admin").start(page, web_base_url, route=handler)

    page.locator("#ext-key-issue-open").click()
    page.locator('#key-select input[value="search"]').check()
    page.locator("#ek-label").fill("422候補")
    page.locator("#ek-modal-submit").click()

    expect(page.locator("#ek-issue-err")).to_have_text("許可されていない world です")
    expect(page.locator("#ek-modal-submit")).to_be_enabled()


def test_ext_key_modal_direct_reentry_blocked_during_issuing(page, web_base_url):
    """issuing 中に openExtKeyModal()/submitExtKeyIssue() を直接呼んでも二重の POST は飛ばない
    （内部ガードはボタンの見た目に依存しない）。"""
    post_count = {"n": 0}
    pending = {}

    def handler(route):
        if route.request.method == "POST" and route.request.url.endswith("/ext/v1/admin/keys"):
            post_count["n"] += 1
            pending["route"] = route
            return
        route.fallback()
    ek = _Ek("admin")
    ek.start(page, web_base_url, route=handler)

    ek.issue(page, "再入テスト")
    expect(page.locator("#ek-modal-submit")).to_be_disabled()
    assert post_count["n"] == 1

    page.evaluate("openExtKeyModal()")
    page.evaluate("submitExtKeyIssue()")
    expect(page.locator("#ek-modal-submit")).to_be_disabled()
    assert post_count["n"] == 1, "issuing 中の直接再入で2本目の POST が飛んだ"

    assert "route" in pending
    pending["route"].fulfill(status=200, content_type="application/json",
                             body=_ek_created("sk-ext-mockreentry", "sk-ext-mockre", "再入テスト"))
    expect(page.locator("#ek-reveal-key")).to_contain_text("sk-ext-mockreentry")
    assert post_count["n"] == 1
