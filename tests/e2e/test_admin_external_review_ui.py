"""使用モデル設定から旧版の外部送信の確認を行う。"""
from __future__ import annotations

import pytest
from mock_api import install_api_mocks


def _open(page, web_base_url, handler):
    install_api_mocks(page)
    model = {"name": "example", "chat": True, "label": "調査用", "audience": "all"}
    config = {"connections": {"cloud": {"name": "試験用", "models": [model]}},
              "cloud_endpoint": {"kind": "azure", "assignable": True, "base_url": "https://test.example.invalid"},
              "indices": [], "uses": [], "revision": "test", "target_revision": "shown"}
    page.route("**/admin/ai", lambda route: route.fulfill(json=config))
    page.route("**/admin/ai/external-review", handler)
    page.goto(f"{web_base_url}/admin.html#model-settings")
    return page.locator("[data-external-review]")


@pytest.mark.slow
def test_review_confirms_scope_preserves_draft_and_only_migrates_once(page, web_base_url):
    from playwright.sync_api import expect

    review = {"state": "pending", "routes": ["simple", "jobs"], "revision": "0",
              "simple_count": 2, "actions": ["approve", "keep_local"]}
    changes, prompts = [], []

    def serve(route):
        if route.request.method == "PUT":
            change = route.request.post_data_json
            changes.append(change)
            state, actions = {"approve": ("approved", ["revoke", "keep_local"]),
                              "revoke": ("pending", ["approve", "keep_local"]),
                              "keep_local": ("local", ["approve"])}[change["action"]]
            review.update(state=state, actions=actions, revision=str(len(changes)), simple_count=0,
                          decided_at="2026-01-15T12:00:00Z", decided_by="<admin-test>")
        route.fulfill(json={"target_revision": "shown", **review})

    page.on("dialog", lambda d: (prompts.append(d.message), d.dismiss() if len(prompts) == 1 else d.accept()))
    panel = _open(page, web_base_url, serve)
    expect(panel).to_contain_text("承認待ち")
    expect(panel).to_contain_text("外部連携からの調査依頼")
    expect(panel).to_contain_text("Azure OpenAI")
    expect(panel).to_contain_text("接続確認、モデルの動作確認")
    expect(panel).not_to_contain_text("個人ファイル")
    default = page.get_by_role("radio", name="調査用 を既定にする")
    default.click()
    approve = panel.get_by_role("button", name="外部送信を承認")
    approve.click()
    assert not changes
    assert all(text in prompts[0] for text in ["2人", "自動", "外部連携からの調査依頼", "利用料金", "運用アシスタント", "未保存"])
    approve.click()
    expect(panel).to_contain_text("外部送信承認済み")
    expect(panel).to_contain_text("<admin-test>")
    expect(panel).to_contain_text("2026-01-")
    panel.get_by_role("button", name="承認を撤回").click()
    expect(panel).to_contain_text("承認待ち")
    assert "送れません" in prompts[-1]
    panel.get_by_role("button", name="社内AIで継続").click()
    expect(panel).to_contain_text("Ollamaが使えなければ")
    assert "モデル設定は変更しません" in prompts[-1]
    expect(default).to_be_checked()
    expect(page.locator("[data-action=methods] button.ai-save")).to_be_enabled()
    assert changes == [dict(action=action, revision=str(i), confirmed=True)
                       for i, action in enumerate(["approve", "revoke", "keep_local"])]


@pytest.mark.slow
def test_review_fresh_install_and_invalid_or_stale_settings(page, web_base_url):
    from playwright.sync_api import expect

    review = {"state": "not_required", "routes": [], "actions": [], "simple_count": 0}
    changes = []

    def serve(route):
        if route.request.method == "PUT":
            changes.append(route.request.post_data_json)
            review.update(state="pending", broken=True, routes=["unselected"], actions=[])
            return route.fulfill(status=409, json={"detail": "設定が変更されました。"})
        route.fulfill(json={"target_revision": "shown", **review})

    page.on("dialog", lambda d: d.accept())
    panel = _open(page, web_base_url, serve)
    expect(panel).to_contain_text("移行時の確認は不要")
    expect(panel).not_to_contain_text("承認待ち")
    expect(panel.get_by_role("button")).to_have_count(0)
    review.update(state="pending", actions=["convert_simple"], simple_count=1, revision="before")
    page.reload()
    expect(panel).to_contain_text("確認が必要な処理はありません")
    panel.get_by_role("button", name="簡易回答を自動に移行").click()
    expect(panel).to_contain_text("設定が変更されました")
    panel.get_by_role("button", name="状態を再取得").click()
    expect(panel).to_contain_text("復旧が必要")
    expect(panel.get_by_role("button")).to_have_count(0)
    assert changes == [dict(action="convert_simple", revision="before", confirmed=True)]


@pytest.mark.slow
def test_review_cannot_approve_after_refresh_with_an_old_default_on_screen(page, web_base_url):
    from playwright.sync_api import expect

    changes = []

    def serve(route):
        if route.request.method == "PUT":
            changes.append(route.request.post_data_json)
            return route.fulfill(status=409, json={"detail": "設定が変更されました。"})
        route.fulfill(json=dict(state="pending", routes=["jobs"], revision="sample",
                                target_revision="new" if changes else "shown", actions=["approve"]))

    page.on("dialog", lambda d: d.accept())
    panel = _open(page, web_base_url, serve)
    panel.get_by_role("button", name="外部送信を承認").click()
    panel.get_by_role("button", name="状態を再取得").click()
    expect(panel).to_contain_text("ページを再読み込み")
    expect(panel.get_by_role("button")).to_have_count(0)
    assert len(changes) == 1
