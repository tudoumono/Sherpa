"""管理画面の運用アシスタント専用の送信許可と、調査中の追加確認。"""
from __future__ import annotations

import pytest
from mock_api import install_api_mocks


@pytest.mark.slow
def test_ops_cloud_assignment_reapproval_revoke_and_reset(page, web_base_url):
    from playwright.sync_api import expect

    install_api_mocks(page)
    names = ["assist-a", "assist-b"]
    models = [{"name": m, "chat": True, "audience": "admin", "label": m} for m in names]
    models[1]["audience"] = "all"
    status = {"external": True, "kind": "azure", "host": "test.example.invalid", "model": names[0],
              "approved": False, "available": False, "reason": "以前の指定です。再承認して指定してください。"}
    config = {"connections": {"cloud": {"name": "試験用", "models": models}},
              "cloud_endpoint": {"kind": "azure", "base_url": "https://test.example.invalid/openai/v1", "assignable": True},
              "ops_model": ["cloud", names[0]], "ops_status": status, "indices": [], "uses": [], "revision": "0"}
    posts, prompts = [], []

    def save(route):
        change = route.request.post_data_json
        posts.append(change)
        config["revision"] = str(len(posts))
        if change["purpose"] == "ops_approve":
            status.update(approved=True, available=True, reason="", model=change["model"],
                          approved_by="admin-test", approved_at="2026-01-01T00:00:00Z")
            config.update(ops_active=status, ops_model=["cloud", change["model"]])
        else:
            config.update(ops_active=None)
            status.update(approved=False, available=False, reason="調査には外部送信の許可が必要です。")
            if change["purpose"] == "ops_reset":
                config.update(ops_model=None)
        route.fulfill(json={"ok": True})

    def investigations(route):
        target = {**status, "target": status["model"]} if status["available"] else None
        route.fulfill(json={"items": [], "checks": [], "destination": target, "problem": status["reason"]})

    page.on("dialog", lambda d: (prompts.append(d.message), d.accept()))
    page.route("**/admin/ai", lambda r: r.fulfill(json=config))
    page.route("**/admin/ai/use", save)
    page.route("**/admin/investigations?*", investigations)
    page.goto(f"{web_base_url}/admin.html#investigate")
    expect(page.locator(".adm-discussion")).to_contain_text("何を調べますか")
    current = page.locator("summary", has_text="使用するモデル")
    expect(current).to_contain_text("以前の指定です")
    question = page.get_by_label("調査内容")
    question.fill("入力中の質問")
    current.click()
    panel = page.locator(".admin-ai section").filter(has=page.get_by_role("heading", name="運用アシスタント"))
    expect(panel).to_contain_text("以前の指定です")
    expect(panel).to_contain_text("未承認")
    for text in ["Azure OpenAI", "test.example.invalid/openai/v1", "assist-a", "料金", "通常チャットや外部連携"]:
        expect(panel).to_contain_text(text)
    panel.get_by_text("送信する場合がある情報").click()
    expect(panel.get_by_text("監査記録", exact=False)).to_be_visible()
    old = panel.get_by_role("button", name="再承認して指定")
    new = panel.get_by_role("button", name="外部送信を許可して専用に指定")

    for name, button in zip(names, [old, new], strict=True):
        button.click()
        expect(panel.locator('form[data-action="ops_approve"]').filter(has_text=name)).to_contain_text("専用に指定中")
        expect(page.get_by_role("dialog")).to_have_count(0)
        assert not prompts
        expect(panel).to_contain_text("承認済み")
        expect(panel).to_contain_text("admin-test")
        expect(current).to_contain_text(name)
        expect(question).to_have_value("入力中の質問")
        assert posts[-1] == dict(purpose="ops_approve", revision=str(len(posts)-1), connection="cloud", model=name, approved=True)

    panel.get_by_role("button", name="外部送信の許可を解除").click()
    expect(panel).to_contain_text("利用不可")
    expect(panel).to_contain_text("現在の送信先（専用）")
    expect(old).to_be_visible()
    panel.get_by_role("button", name="専用指定を解除してシステム既定に戻す").click()
    expect(panel).to_contain_text("現在の送信先（システム既定）")
    expect(panel).to_contain_text("未承認")
    assert len(prompts) == 2
    assert posts[2:] == [dict(purpose=action, revision=str(i), connection="", model="", approved=True)
                         for i, action in enumerate(["ops_revoke", "ops_reset"], 2)]


@pytest.mark.slow
def test_ops_approved_conversation_only_confirms_paid_checks(page, web_base_url):
    from playwright.sync_api import expect

    install_api_mocks(page)
    target = {"kind": "openai", "host": "test.example.invalid", "model": "assist", "target": "one"}
    check = {"id": "codex.codex", "label": "回答の確認", "may_charge": True}
    history = {"id": 42, "title": "調査", "revision": 0, "target": target["target"], "turns": []}
    posts, prompts = [], []

    def submit(route):
        posts.append(route.request.post_data_json)
        history["revision"] += 1
        history["turns"].append({"role": "assistant", "text": f"回答{len(posts)}", "checks": [check["id"]]})
        route.fulfill(json={"id": history["id"]})

    page.route("**/admin/investigations?*", lambda r: r.fulfill(json={
        "items": [], "checks": [check], "destination": target}))
    page.route("**/admin/investigations", submit)
    page.route("**/admin/investigations/42", lambda r: r.fulfill(json=history))
    page.on("dialog", lambda d: (prompts.append(d.message), d.accept()))
    page.goto(f"{web_base_url}/admin.html#investigate")
    thread = page.locator(".adm-discussion")
    expect(thread).to_contain_text("何を調べますか")
    question = page.get_by_label("調査内容")
    for i, text in enumerate(["稼働状況を確認", "続き"], 1):
        question.fill(text)
        question.press("Enter")
        expect(thread).to_contain_text(f"回答{i}")
    assert not prompts
    page.get_by_label("回答の確認", exact=False).check()
    page.get_by_role("button", name="選択して確認し、調査を続ける").click()
    expect(thread).to_contain_text("回答3")
    assert len(prompts) == 1 and "費用" in prompts[0]
    assert [p["confirm_charge"] for p in posts] == [False, False, True]


@pytest.mark.slow
def test_ops_draft_cannot_silently_switch_to_cloud(page, web_base_url):
    from playwright.sync_api import expect

    install_api_mocks(page)
    target = {"kind": "ollama", "host": "localhost", "model": "local", "target": "one"}
    posts, prompts = [], []
    page.route("**/admin/investigations?*", lambda r: r.fulfill(json={
        "items": [], "checks": [], "destination": target}))
    page.route("**/admin/investigations", lambda r: (posts.append(r.request.post_data_json), r.fulfill(status=409)))
    page.on("dialog", lambda d: (prompts.append(d.message), d.dismiss()))
    page.goto(f"{web_base_url}/admin.html#investigate")
    expect(page.locator(".adm-discussion")).to_contain_text("何を調べますか")
    question = page.get_by_label("調査内容")
    question.fill("内部で確認したい質問")
    target.update(kind="azure", host="cloud.example.invalid", model="remote", target="two")
    page.get_by_role("button", name="調査履歴").click()
    page.get_by_label("調査名と本文").fill("昨日")
    expect(page.locator(".adm-thread")).to_contain_text("cloud.example.invalid")
    question.press("Enter")
    expect(question).to_have_value("内部で確認したい質問")
    assert len(prompts) == 1 and "cloud.example.invalid" in prompts[0] and not posts
