"""システム管理の画面切替・権限・未保存の変更・状態の取得失敗。"""
from __future__ import annotations

import pytest
from mock_api import SYSTEM_SETTINGS_VIEW, USER_MEMBER, install_api_mocks

_PAGES = (
    ("dashboard", "ダッシュボード", "サービスとワーカー"),
    ("investigate", "運用アシスタント", "何を調べますか？"),
    ("connections", "接続先登録", "クラウドの接続先を保存"),
    ("profiles", "モデル登録", "一覧を取得"),
    ("model-settings", "使用モデル設定", "調べ方とAIの割り当て"),
    ("chat-options", "チャット設定", "思考の強さ"),
    ("vector-settings", "ベクトル設定", "検索時の総待ち時間"),
    ("folders", "登録フォルダ", "#currentcard"),
    ("ingest-settings", "取り込み設定", "#tabpanel-ingest"),
    ("jobs", "処理状況の詳細確認", "取り込み履歴なし"),
    ("resources", "リソース", "ワーカーの状態"),
    ("checks", "動作確認", "選択した項目を確認"),
    ("advanced", "詳細設定", "#tabpanel-research"),
    ("users", "ユーザー", "#csv-open"),
    ("policies", "利用制限", "#tabpanel-chat"),
    ("integrations", "API公開設定", "#tabpanel-extkeys"),
    ("notifications", "外部への通知", "通知先は登録されていません。"),
    ("usage", "利用統計", "#period-start"),
    ("answers", "回答履歴", "該当する保存済み回答はありません。"),
    ("errors", "障害・警告", "直近30日間の回答の障害（最大500件）と、監査ログの最新500件"),
    ("audit", "監査ログ", "#audit-table"),
)


def _install_console(page):
    settings = {**SYSTEM_SETTINGS_VIEW, "search_embed_timeout_s": {
        "configured": None, "default": 10, "effective": 10, "min": 1, "max": 60}}
    install_api_mocks(page, system_settings=settings)
    check = {"id": "codex.codex_tools", "label": "資料一覧の取得", "group": "総合", "path": "codex",
             "may_charge": True, "temporary_write": False}
    responses = {
        "admin/ai": {"cloud_endpoint": {"kind": "openai", "base_url": "https://api.openai.com/v1", "assignable": True},
                     "connections": {"cloud": {"name": "試験用", "models": []}},
                     "image": {"openai": True}, "indices": [], "uses": [], "revision": "sample"},
        "admin/ops/resources": {"at": "2026-01-01T00:00:00Z", "server": {"swap_io": {}}, "app": {},
                                "processes": [], "workers": [{"id": "answer", "label": "回答", "active": 0,
                                                             "status": "ok", "reason": "待機中"}]},
        "admin/ops/checks": {"checks": [check], "history": []},
        "admin/investigations?*": {"items": [], "checks": [], "destination": None, "problem": "未設定"},
        "admin/answers?*": {"items": [], "more": False},
        "ingest/runs?*": {"runs": []},
    }
    for path, response in responses.items():
        page.route("**/" + path, lambda route, _request, data=response: route.fulfill(json=data))


@pytest.mark.slow
def test_admin_switches_all_console_pages(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    page.goto(f"{web_base_url}/admin.html")
    expect(page.locator("#sections a")).to_have_count(21)
    for key, title, content in _PAGES:
        link = page.locator(f'#sections a[href="#{key}"]')
        expect(link).to_have_text(title)
        link.click()
        expect(link).to_have_attribute("aria-current", "page")
        expect(page.locator("#screen-title")).to_have_text(title)
        if content.startswith("#"):
            frame = page.frame_locator(f'#screen iframe[title="{title}"]')
            expect(frame.locator(content)).to_be_visible()
        else:
            expect(page.locator("#screen")).to_contain_text(content)


def test_member_cannot_open_console_by_direct_link(page, web_base_url):
    from playwright.sync_api import expect

    install_api_mocks(page, user=USER_MEMBER)
    requests = []
    page.on("request", lambda req: requests.append(req.url) if "/admin/" in req.url else None)
    page.goto(f"{web_base_url}/admin.html#answers")
    expect(page.locator("#admin-access")).to_have_text("管理者権限が必要です。")
    expect(page.locator("#console")).to_be_hidden()
    assert not requests


def test_cancel_navigation_preserves_draft_and_discard_does_not_save(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    writes = []
    page.on("request", lambda req: writes.append(req.url) if req.method == "PUT" else None)
    url = f"{web_base_url}/admin.html#chat-options"
    page.goto(url)
    limit = page.locator('#screen input[name="chat_max_turns_per_user"]')
    limit.fill("4")
    expect(page.locator("#screen [role=status]")).to_contain_text("まだ保存されていません")
    other = page.locator('#sections a[href="#vector-settings"]')
    page.once("dialog", lambda dialog: dialog.dismiss())
    other.click()
    expect(page).to_have_url(url)
    expect(limit).to_have_value("4")
    page.once("dialog", lambda dialog: dialog.accept())
    other.click()
    expect(page.locator("#screen-title")).to_have_text("ベクトル設定")
    page.locator('#sections a[href="#chat-options"]').click()
    expect(limit).to_have_value("")
    assert not writes


def test_missing_resources_are_not_reported_as_healthy_or_zero(page, web_base_url):
    from playwright.sync_api import expect

    install_api_mocks(page)
    page.route("**/admin/ops/resources", lambda route: route.fulfill(status=503, json={"detail": "計測失敗"}))
    page.goto(f"{web_base_url}/admin.html")
    expect(page.locator("#screen [role=status]")).to_contain_text("リソースの状態を取得できません。")
    expect(page.locator("#screen")).not_to_contain_text("異常はありません")
    expect(page.locator(".adm-grid .adm-box", has_text="実行中の回答")).to_contain_text("未計測")
    page.locator('#sections a[href="#resources"]').click()
    expect(page.locator("#screen")).to_contain_text("計測失敗")


def test_notification_change_only_updates_allowed_hosts(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    writes = []
    page.on("request", lambda r: writes.append(r.post_data_json) if r.method == "PUT" else None)
    page.goto(f"{web_base_url}/admin.html#notifications")
    field = page.locator(".adm-hosts")
    field.fill("hooks.example.test:443")
    page.once("dialog", lambda d: d.dismiss())
    save = page.get_by_role("button", name="変更を保存")
    save.click()
    assert not writes
    page.once("dialog", lambda d: d.accept())
    save.click()
    expect(page.locator("#screen output")).to_have_text("保存しました。")
    assert writes == [{"webhook_allowlist": ["hooks.example.test:443"]}]
    expect(field).to_have_value("hooks.example.test:443")


def test_jobs_filters_current_failures_and_handles_unknown_size(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    items = [{"doc": "a/report.xlsx", "stage": "conversion", "size_bytes": 21, "reason": "unavailable"},
             {"doc": "b/note.doc", "stage": "legacy_conversion", "reason": "unavailable"}]
    page.route("**/worlds/*/status", lambda route: route.fulfill(json={
        "world_id": "w1", "label": "試験", "failed_files": {"items": items, "total": 2}}))
    page.goto(f"{web_base_url}/admin.html#jobs")
    panel = page.locator("[data-results]").first
    expect(panel).to_contain_text("旧形式の変換")
    expect(panel).to_contain_text("未計測")
    page.get_by_role("searchbox", name="失敗を絞り込む").first.fill("xlsx")
    expect(panel).to_contain_text("report.xlsx")
    expect(panel).not_to_contain_text("note.doc")


def test_no_ai_batch_excludes_model_requests(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    sent = []
    def checks(route):
        if route.request.method == "POST":
            sent.append(route.request.post_data_json)
            route.fulfill(json={"conditions": {"source": "system"}, "results": []})
        else:
            route.fulfill(json={"checks": [
                {"id": "codex.codex_tools", "label": "資料一覧", "group": "総合", "path": "codex", "may_charge": True},
                {"id": "api.postgres", "label": "接続確認", "group": "機能別", "path": "api", "may_charge": False},
            ], "history": []})
    page.route("**/admin/ops/checks", checks)
    page.goto(f"{web_base_url}/admin.html#checks")
    page.once("dialog", lambda d: d.accept())
    page.get_by_role("button", name="AI 送信なしの項目を実行").click()
    expect(page.locator("#screen")).to_contain_text("確認が終了しました")
    assert sent == [{"ids": ["api.postgres"], "include_paid": False}]


def test_chat_uses_published_id_without_trusting_a_client_model(page, web_base_url):
    from playwright.sync_api import expect

    install_api_mocks(page)
    token = "b"*64
    page.route("**/chat/methods", lambda r: r.fulfill(json=[
        {"label": "選択用", "description": "手短に確認", "id": token, "model":"sample", "provider":"ollama"}]))
    page.goto(f"{web_base_url}/chat.html")
    page.get_by_role("radio", name="選択用 手短に確認").check()
    expect(page.locator("#turn-method")).to_contain_text("手短に確認")
    page.locator("#method-details summary").click()
    expect(page.locator("#method-model")).to_contain_text("Ollama / sample")
    page.locator("#input").fill("確認してください")
    with page.expect_request("**/chat/turns", timeout=5000) as req:
        page.locator("#send").click()
    body = req.value.post_data_json
    assert body["method_id"] == token and "model" not in body and "ollama_url" not in body


def test_admin_swaps_public_methods_and_keeps_default_label(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    writes, messages = [], []
    local = "http://localhost:11434"
    config = {
        "cloud_endpoint": {"kind": "azure", "base_url": "https://new.example.invalid", "assignable": True},
        "revision": "sample", "indices": [], "chat_default": [local, "fast"],
        "checks": {local: {"fast": "ok"}, "cloud": {"deep": "ng"}},
        "connections": {
            local: {"name": "社内", "models": [
                {"name": "fast", "label": "普段用", "description": "普段の確認", "chat": True, "audience": "all"},
                {"name": "private", "label": "管理", "chat": True, "audience": "admin"},
                {"name": "vector", "embed": True}]},
            "cloud": {"name": "外部", "models": [
                {"name": "deep", "label": "詳しく", "description": "調査用", "chat": True, "audience": "all"}]},
        },
    }

    def respond(route):
        if route.request.method == "PUT":
            writes.append(route.request.post_data_json)
            config.update(writes[-1])
            route.fulfill(json={"ok": True})
        else:
            route.fulfill(json=config)

    page.route("**/admin/ai", respond)
    page.goto(f"{web_base_url}/admin.html#model-settings")
    matrix = page.locator(".ai-matrix")
    expect(matrix.get_by_role("radio")).to_have_count(2)
    page.get_by_role("button", name="普段用 のAIを変更").click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_role("combobox").select_option(label="外部（https://new.example.invalid） / deep ・ 詳しく")
    expect(dialog).to_contain_text("fast → 外部")
    expect(dialog).to_contain_text("deep → 社内")
    dialog.get_by_role("button", name="入れ替える").click()
    expect(matrix.get_by_role("radio", name="普段用 を既定にする")).to_be_checked()
    expect(matrix.locator("tr.chosen")).to_contain_text("失敗")
    save = page.get_by_role("button", name="変更を確認して保存")
    page.once("dialog", lambda d: (messages.append(d.message), d.dismiss()))
    save.click()
    assert not writes and "外部連携" in messages[0] and local in messages[0]
    assert "new.example.invalid" in messages[0] and "api.openai.com" not in messages[0]
    page.once("dialog", lambda d: d.accept())
    save.click()
    expect(page.locator(".admin-ai [role=status]")).to_have_text("保存しました。")
    assert len(writes) == 1 and writes[0]["approved"] and writes[0]["chat_default"] == ["cloud", "deep"]
    assert writes[0]["connections"][local]["models"][0]["description"] == "調査用"
    assert writes[0]["connections"]["cloud"]["models"][0]["label"] == "普段用"
    expect(matrix.locator("tr.chosen")).to_contain_text("普段用")


def test_investigation_reopens_record_and_blocks_changed_target(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    sent = []
    target = {"kind": "Ollama", "host": "example.invalid", "model": "sample", "target": "one"}
    record = {"id": 42, "title": "過去の調査", "revision": 3, "target": "one",
              "turns": [{"role": "assistant", "text": "前回の結果", "at": "2026-01-01T00:00:00Z"}]}

    def submit(route):
        sent.append(route.request.post_data_json)
        target["target"] = "two"
        route.fulfill(json={"id": 42})

    page.route("**/admin/investigations?*", lambda r: r.fulfill(json={
        "items": [], "checks": [], "destination": target}))
    page.route("**/admin/investigations", submit)
    page.route("**/admin/investigations/42", lambda r: r.fulfill(json=record))
    page.on("dialog", lambda d: d.accept())
    page.goto(f"{web_base_url}/admin.html#investigate")
    expect(page.locator(".adm-discussion")).to_contain_text("何を調べますか")
    question = page.get_by_label("調査内容")
    question.fill("稼働状況")
    question.press("Enter")
    expect(page.locator(".adm-discussion")).to_contain_text("前回の結果")
    question.fill("続き")
    question.press("Enter")
    expect(page.locator(".adm-thread [role=status]")).to_contain_text("送信先が変わりました")
    assert [r["target"] for r in sent] == ["one"]
