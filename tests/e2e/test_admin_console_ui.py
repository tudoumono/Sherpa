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
    ("tool-settings", "ツールの有効無効", "全利用者の次の回答"),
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
    ("logs", "ログ管理", "#tabpanel-logs"),
    ("audit", "監査ログ", "#audit-table"),
    ("chat-plugins", "チャットプラグイン", "プラグインが見つかりません。配置先の各フォルダに manifest.json と prompt.md を置いて再読み込みしてください。"),
)


def _install_console(page):
    settings = {**SYSTEM_SETTINGS_VIEW, "search_embed_timeout_s": {
        "configured": None, "default": 10, "effective": 10, "min": 1, "max": 60}}
    install_api_mocks(page, system_settings=settings)
    check = {"id": "codex.codex_tools", "label": "資料一覧の取得", "group": "総合", "path": "codex",
             "may_charge": True, "temporary_write": False}
    responses = {
        "admin/chat-plugins/reload": {"items": [], "worker_status": "ok", "checked_at": "2026-01-01T00:00:00Z"},
        "admin/ai": {"cloud_endpoint": {"kind": "openai", "base_url": "https://api.openai.com/v1", "assignable": True},
                     "connections": {"cloud": {"name": "試験用", "models": []}},
                     "image": {"openai": True}, "indices": [], "uses": [], "checks": {}, "revision": "sample"},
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
    expect(page.locator("#sections a")).to_have_count(len(_PAGES))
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


def test_cloud_preview_checks_connection_without_a_model_or_save(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    calls, prompts, saves = [], [], []

    def preview(route):
        calls.append(route.request.post_data_json)
        if len(calls) == 1:
            return route.fallback()
        route.fulfill(json={"ok": False, "provider": "connection", "model": "",
                            "detail": "モデル一覧を取得できませんでした（HTTP 404）。"})

    page.route("**/admin/settings/openai-endpoint-test", preview)
    page.on("request", lambda req: saves.append(req.url) if req.method == "PUT" else None)
    page.on("dialog", lambda dialog: (prompts.append(dialog.message), dialog.accept()))
    page.goto(f"{web_base_url}/admin.html#connections")
    form = page.locator('form[data-action="cloud"]')
    form.locator('[name="kind"]').select_option("azure")
    url = "https://preview.example.com/openai/v1"
    form.locator('[name="url"]').fill(url)
    form.locator('[name="secret"]').fill("sample-input")
    button = form.get_by_role("button", name="保存前に接続確認")
    button.click()
    expect(form.locator("output")).to_contain_text("設定は保存していません")
    box = button.bounding_box()
    assert form.locator("output").bounding_box()["y"] >= box["y"] + box["height"]
    expect(form.locator("output")).to_contain_text("モデル登録")
    assert url in prompts[0] and "モデル一覧" in prompts[0] and "sample-input" not in prompts[0]
    assert calls[0]["provider"] == "connection" and calls[0]["openai_base_url"] == url
    assert "model" not in calls[0]
    button.click()
    expect(form.locator("output")).to_contain_text("HTTP 404")
    expect(form.locator("output")).not_to_contain_text("デプロイ名")
    assert not saves


def test_registered_connection_feedback_stays_below_its_button(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    page.on("dialog", lambda dialog: dialog.accept())
    page.route("**/admin/ai/models", lambda route: route.fulfill(json={"models": []}))
    page.goto(f"{web_base_url}/admin.html#connections")
    form = page.locator('form[data-action="edit"][data-addr="cloud"]')
    button = form.get_by_role("button", name="接続確認", exact=True)
    result = form.locator("output")
    status = page.locator(".admin-ai > [role=status]")
    button.click()
    expect(result).to_contain_text("接続できました")
    box = button.bounding_box()
    assert result.bounding_box()["y"] >= box["y"] + box["height"]
    expect(status).to_be_empty()

    page.route("**/admin/ai/models", lambda route: route.fulfill(status=403, json={"detail": "認証エラー"}))
    button.click()
    expect(result).to_contain_text("確認に失敗しました。認証エラー")
    expect(status).to_be_empty()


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


def _run(kind, total, results, **fields):
    return {"run_id": "sample", "kind": kind, "state": "running", "total": total, "results": results,
            "started_at": "2026-01-01T00:00:00Z", **fields}


def test_no_ai_batch_excludes_model_requests(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    sent, history = [], []
    run = _run("system", 1, [{"id": "api.postgres", "label": "接続確認", "status": "ok", "elapsed_ms": 13}],
               state="completed", conditions={"source": "system"})

    def start(route):
        sent.append(route.request.post_data_json)
        history.append(run)
        route.fulfill(status=202, json=run)

    page.route("**/admin/ops/checks", lambda route: route.fulfill(json={"checks": [
        {"id": "codex.codex_tools", "label": "資料一覧", "group": "総合", "path": "codex", "may_charge": True},
        {"id": "api.postgres", "label": "接続確認", "group": "機能別", "path": "api", "may_charge": False},
    ], "history": history}))
    page.route("**/admin/ops/background", lambda r: r.fulfill(json={"system": run if history else None}))
    page.route("**/admin/ops/checks?background=true", start)
    page.goto(f"{web_base_url}/admin.html#checks")
    page.once("dialog", lambda d: d.accept())
    page.get_by_role("button", name="AI 送信なしの項目を実行").click()
    expect(page.locator(".ops-progress")).to_contain_text("成功 1件")
    progress = page.locator(".ops-progress")
    expect(progress.get_by_role("progressbar")).to_have_count(0)
    progress.get_by_role("button", name="結果を閉じる").click()
    expect(progress).to_be_hidden()
    page.reload()
    expect(page.locator("#screen details > summary").first).to_contain_text("sample")
    expect(progress).to_be_hidden()
    assert sent == [{"ids": ["api.postgres"], "include_paid": False}]


@pytest.mark.slow
def test_dismiss_finished_notice_keeps_failure_on_checks_page(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    job = _run("system", 1, [])
    page.route("**/admin/ops/background", lambda r: r.fulfill(json={"system": job}))
    previous = _run("system", 1, [{"id": "api.sample", "status": "ok", "elapsed_ms": 10}],
                    state="completed", conditions={"source": "system"})
    page.route("**/admin/ops/checks", lambda r: r.fulfill(json={"checks": [], "history": [previous]}))
    page.goto(f"{web_base_url}/admin.html#resources")
    notice = page.locator("#admin-background")
    expect(notice).to_contain_text("実行中")
    expect(notice.get_by_role("button")).to_have_count(0)
    job.update(state="failed", error="確認を開始できませんでした")
    notice.get_by_role("button", name="システムの動作確認の通知を閉じる").click()
    expect(notice).to_be_empty()
    page.locator('#sections a[href="#checks"]').click()
    expect(page.locator(".ops-progress")).to_contain_text(job["error"])
    expect(page.locator("#screen details > summary").first).to_contain_text("成功 1件")


@pytest.mark.slow
def test_model_check_survives_switch_and_notifies_without_saving(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    posts = []
    data = {"system": None, "model": None, "disk": None}
    first = {"id": "codex.codex", "label": "回答の確認", "status": "ok", "elapsed_ms": 120}

    def start(route):
        posts.append(route.request.post_data_json)
        run = _run("model", 2, [first], model="sample-model", connection="試験用", current="道具の確認")
        data["model"] = run
        route.fulfill(status=202, json=run)

    page.route("**/admin/ops/background", lambda route: route.fulfill(json=data))
    page.route("**/admin/ai/use?background=true", start)
    page.goto(f"{web_base_url}/admin.html#profiles")
    form = page.locator("form[data-action=model]")
    form.locator("[name=model]").fill("sample-model")
    form.locator("[name=chat]").check()
    prompts = []

    def accept(dialog):
        prompts.append(dialog.message)
        dialog.accept()

    page.on("dialog", accept)
    form.get_by_role("button", name="動作確認").click()
    progress = page.locator(".ops-progress")
    expect(progress).to_contain_text("1 / 2 件")
    expect(progress.get_by_role("button", name="結果を閉じる")).to_have_count(0)
    page.locator('#sections a[href="#checks"]').click()
    expect(page.get_by_role("button", name="すべて実行")).to_be_disabled()
    page.locator('#sections a[href="#profiles"]').click()
    expect(form.locator("[name=model]")).to_have_value("")
    expect(progress).to_contain_text("試験用 / sample-model")
    expect(progress).to_contain_text("回答の確認")
    expect(progress).to_contain_text("処理中　道具の確認")
    page.locator('#sections a[href="#resources"]').click()
    notice = page.locator('#admin-background a[href="#profiles"]')
    expect(notice).to_contain_text("実行中")
    data["model"].update(state="completed", current=None, results=[
        first, {"id": "codex.sample_tools", "label": "道具の確認", "status": "ng", "elapsed_ms": 10, "reason": "応答なし"}])
    expect(notice).to_contain_text("失敗 1件 ・ 成功 1件（2 / 2 件）")
    notice.click()
    expect(progress).to_contain_text("応答なし")
    expect(progress.locator('[role="status"]')).to_contain_text("失敗 1件 ・ 成功 1件")
    expect(progress.locator('tbody tr').first).to_contain_text("失敗")
    expect(form.get_by_role("button", name="動作確認")).to_be_enabled()
    assert len(posts) == 1 and posts[0]["purpose"] == "check" and posts[0]["approved"]
    assert "料金" in prompts[0] and "保存していない変更" in prompts[1]


@pytest.mark.slow
def test_disk_scan_restores_partial_results_and_stops_without_rerunning(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    posts = []
    data = {"system": None, "model": None, "disk": None}

    def start(route):
        posts.append(route.request.method)
        data["disk"] = _run("disk", 3, [{"label": "解析結果", "bytes": 2048}], current="OCR 観測記録")
        route.fulfill(status=202, json=data["disk"])

    def cancel(route):
        posts.append(route.request.method)
        data["disk"].update(state="cancelled", current=None)
        route.fulfill(json=data["disk"])

    page.route("**/admin/ops/background", lambda route: route.fulfill(json=data))
    page.route("**/admin/ops/disk", start)
    page.route("**/admin/ops/background/sample/cancel", cancel)
    page.goto(f"{web_base_url}/admin.html#resources")
    page.on("dialog", lambda dialog: dialog.accept())
    measure = page.get_by_role("button", name="ディスクの内訳を計測")
    measure.click()
    progress = page.locator(".ops-progress")
    expect(progress).to_contain_text("1 / 3 件")
    page.reload()
    expect(progress).to_contain_text("OCR 観測記録")
    expect(measure).to_be_disabled()
    progress.get_by_role("button", name="中止する").click()
    expect(progress).to_contain_text("中止しました")
    expect(progress).to_contain_text("2.0 KiB")
    expect(measure).to_be_enabled()
    progress.get_by_role("button", name="結果を閉じる").click()
    expect(progress).to_be_hidden()
    page.get_by_role("button", name="前回の計測結果を表示").click()
    expect(progress).to_contain_text("2.0 KiB")
    assert posts == ["POST", "POST"]


def test_chat_uses_published_id_without_trusting_a_client_model(page, web_base_url):
    from playwright.sync_api import expect

    install_api_mocks(page)
    token = "b"*64
    page.route("**/chat/methods", lambda r: r.fulfill(json=[
        {"label": "選択用", "description": "手短に確認", "id": token, "model":"sample", "provider":"ollama"}]))
    page.goto(f"{web_base_url}/chat.html")
    page.get_by_role("combobox", name="調べ方").select_option(label="選択用")
    expect(page.locator("#method-description")).to_have_text("手短に確認")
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
                {"name": "fast", "external": True, "label": "普段用", "description": "普段の確認", "chat": True, "audience": "all"},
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
    assert "外部利用を解除" in messages[0]
    assert not writes and "外部連携" in messages[0] and local in messages[0]
    assert "new.example.invalid" in messages[0] and "api.openai.com" not in messages[0]
    page.once("dialog", lambda d: d.accept())
    save.click()
    expect(page.locator(".admin-ai [role=status]")).to_have_text("保存しました。")
    assert len(writes) == 1 and writes[0]["approved"] and writes[0]["chat_default"] == ["cloud", "deep"]
    assert writes[0]["connections"][local]["models"][0]["description"] == "調査用"
    assert not writes[0]["connections"][local]["models"][0]["external"]
    assert not writes[0]["connections"]["cloud"]["models"][0].get("external")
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


def test_ops_model_and_route_evidence(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    posts = []
    addr = "http://localhost:11438"
    target = {"kind": "ollama", "model": "sample", "host": "localhost:11438", "target": "one"}
    config = {"connections": {addr: {"name": "調査用", "models": [
        {"name": "sample", "chat": True, "audience": "admin", "label": "専用"}]}},
        "revision": "rev", "uses": [], "indices": [], "cloud_endpoint": {"kind": "openai"}}

    def save(route):
        posts.append(route.request.post_data_json)
        config.update(ops_model=[addr, "sample"], ops_active=target)
        route.fulfill(json={"ok": True})

    prompts = []
    page.on("dialog", lambda d: (prompts.append(d.message), d.accept()))
    page.route("**/admin/ai", lambda r: r.fulfill(json=config))
    page.route("**/admin/ai/use", save)
    page.goto(f"{web_base_url}/admin.html#model-settings")
    expect(page.locator("[data-action=ops]")).to_contain_text("Ollama")
    page.get_by_role("button", name="専用に指定", exact=True).click(timeout=5000)
    expect(page.locator("[data-action=ops]")).to_contain_text("専用に指定中")
    assert not prompts
    assert posts == [dict(connection=addr, model="sample", purpose="ops", revision="rev", approved=True)]
    view = {"available": True, "partial": True, "documents": [
        {"doc": "D1", "path": "example/main.py", "found": True, "ranks": [2], "ranges": [[2, 6]],
         "opened": True, "referenced": True}], "route": [{"tool": "read_doc", "status": "ok", "docs": []}]}
    turn = {"role": "assistant", "text": "D1を確認", "references": [{"source": "route", "id": 12, "view": view}]}
    page.route("**/admin/investigations?*", lambda r: r.fulfill(json={"items": [], "checks": [], "destination": target}))
    page.route("**/admin/investigations", lambda r: r.fulfill(json={"id": 42}))
    page.route("**/admin/investigations/42", lambda r: r.fulfill(json={
        "id": 42, "title": "調査", "revision": 1, "target": "one", "turns": [turn]}))
    page.goto(f"{web_base_url}/admin.html#investigate")
    question = page.get_by_label("調査内容")
    expect(page.locator(".adm-discussion")).to_contain_text("何を調べますか")
    question.fill("回答 A-12 を調べて")
    question.press("Enter")
    article = page.locator(".adm-message")
    for item in ("example/main.py", "2位", "2〜6行", "省略"):
        expect(article).to_contain_text(item)
    article.locator("summary").first.click()
    article.get_by_text("道具の実行順").click()
    expect(article.get_by_text("read_doc", exact=False)).to_be_visible()


def test_method_template_add_and_assign(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    addr = "http://localhost:11434"
    config = {"connections": {addr: {"name": "Ollama", "models": [{"name": "demo", "chat": True}]}},
              "suggest_standard": True, "indices": [], "revision": "r", "uses": [],
              "templates": [{"label": name, "description": "説明"} for name in ["手早く", "標準", "じっくり"]]}
    writes = []

    def respond(route):
        if route.request.method == "PUT":
            writes.append(route.request.post_data_json)
            config.update(writes[-1])
        route.fulfill(json=config)

    page.route("**/admin/ai", respond)
    page.goto(f"{web_base_url}/admin.html#model-settings")
    expect(page.locator("[data-assign]")).to_have_count(3)
    page.get_by_role("button", name="調べ方を追加").click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("表示名").fill("レビュー")
    dialog.get_by_label("利用者向けの説明").fill("変更内容の確認")
    dialog.get_by_role("button", name="保存").click()
    expect(page.locator("[data-assign]")).to_have_count(4)
    assert "chat_default" not in writes[0]
    page.get_by_role("button", name="標準 のAIを割り当て").click()
    dialog.get_by_label("割り当てるAI").select_option("0")
    expect(dialog.get_by_label("既定にする")).to_be_checked()
    page.once("dialog", lambda d: d.dismiss())
    dialog.get_by_role("button", name="割り当てて公開").click()
    assert len(writes) == 1
    page.once("dialog", lambda d: d.accept())
    dialog.get_by_role("button", name="割り当てて公開").click()
    expect(page.locator("[data-assign]")).to_have_count(3)
    expect(page.get_by_role("radio", name="標準 を既定にする")).to_be_checked()
    assert writes[-1]["chat_default"] == [addr, "demo"]
    assert writes[-1]["connections"][addr]["models"][0]["audience"] == "all"


def test_external_method_checkbox_requires_public_chat(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    page.goto(f"{web_base_url}/admin.html#profiles")
    form = page.locator('form[data-action="model"]').first
    expect(form.locator("details summary")).to_be_hidden()
    form.locator('[name="chat"]').check()
    form.locator("details summary").click()
    external = form.get_by_label("外部アプリからの選択を許可")
    expect(external).to_be_disabled()
    form.locator('[name="audience"]').select_option("all")
    expect(external).to_be_enabled()
    external.check()
    form.locator('[name="model"]').fill("another")
    expect(external).not_to_be_checked()
    external.check()
    form.locator('[name="audience"]').select_option("admin")
    expect(external).to_be_disabled()
    expect(external).not_to_be_checked()


def test_history_route_summary_and_details(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    row = {"message_id": 12, "question": "架空の質問", "answer": "回答"}
    page.route("**/admin/answers?*", lambda r: r.fulfill(json={"items": [row]}))
    view = {"available": True, "partial": True, "route": [], "documents": [
        {"doc": "D1", "path": "sample/a.py", "found": True, "opened": True, "ranges": [[2, 6]],
         "ledger": True, "referenced": False, "ranks": [1]},
        {"doc": "D2", "opened": None, "ranges": [], "failed": True},
        {"doc": "D3", "opened": None, "ranges": []}]}
    page.route("**/admin/answers?fmt=route&query=A-12", lambda r: r.fulfill(json=view))
    page.goto(f"{web_base_url}/admin.html#answers")
    page.get_by_role("button", name="架空の質問").click()
    route = page.locator(".adm-route")
    expect(route.locator("summary")).to_contain_text("台帳に記載 1 件 ／ 回答の根拠 0 件")
    expect(route.get_by_text("sample/a.py", exact=False)).to_be_hidden()
    route.locator("summary").click()
    for text in ("sample/a.py", "2〜6行", "読み取れなかった", "読み取り未確認"):
        expect(route.get_by_text(text, exact=False)).to_be_visible()


@pytest.mark.slow
def test_model_default_is_scoped_to_connection_and_results_keep_drafts(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    local = "http://localhost:11434"
    config = {"revision": "sample", "indices": [], "uses": [], "image": {"openai": True, "ollama": True},
              "cloud_endpoint": {"kind": "openai", "base_url": "https://example.invalid", "assignable": True},
              "chat_default": ["cloud", "same"], "checks": {"cloud": {"same": "ok"}, local: {"same": "ng"}},
              "check_failures": {local: {"same": ["道具", "画像"]}},
              "connections": {addr: {"name": name, "models": [
                  {"name": "same", "label": name, "chat": True, "audience": "all"}]}
                              for addr, name in (("cloud", "クラウド"), (local, "Ollama"))}}
    job = _run("model", 1, [], model="same", connection="クラウド")
    page.route("**/admin/ai", lambda r: r.fulfill(json=config))
    page.route("**/admin/ops/background", lambda r: r.fulfill(json={"system": None, "model": job, "disk": None}))
    page.goto(f"{web_base_url}/admin.html#profiles")
    expect(page.locator('.ai-chat-default')).to_have_count(1)
    expect(page.locator('form[data-addr="cloud"] .ai-chat-default')).to_have_text("チャットの既定")
    expect(page.locator('[data-saved-check]').first).to_contain_text("成功")
    expect(page.locator('[data-saved-check]').last).to_contain_text("失敗（道具・画像）")
    page.locator('#sections a[href="#model-settings"]').click()
    local_choice = page.get_by_role("radio", name="Ollama を既定にする")
    local_choice.check()
    config["checks"]["cloud"]["same"] = "ng"
    config["check_diagnostics"] = {"cloud": {"same": [
        {"checks": "回答", "title": "接続先またはモデル（404）", "hint": "接続先 URL を確認してください。"}]}}
    job.update(state="completed", results=[{"id": "codex.codex", "label": "応答", "status": "ng", "elapsed_ms": 4}])
    expect(page.locator(".ai-matrix tbody tr").first).to_contain_text("失敗")
    page.locator(".ai-matrix .ai-diagnosis summary").click()
    expect(page.locator(".ai-matrix .ai-diagnosis p")).to_contain_text("接続先 URL")
    expect(local_choice).to_be_checked()
    expect(page.get_by_role("button", name="変更を確認して保存")).to_be_enabled()

    stale = {**config, "checks": {"cloud": {"same": "ok"}}}
    page.route("**/admin/ai", lambda r: r.fulfill(json=stale), times=1)
    page.on("dialog", lambda d: d.accept())
    page.locator('#sections a[href="#profiles"]').click()
    expect(page.locator(".ops-progress")).to_contain_text("失敗 1件")
    page.get_by_role("button", name="結果を閉じる").click()
    expect(page.locator(".ops-progress")).to_be_hidden()
    expect(page.locator('[data-saved-check]').first).to_contain_text("失敗")
    expect(page.locator('form[data-addr="cloud"] .ai-diagnosis summary')).to_contain_text("404")
    page.locator('#sections a[href="#resources"]').click()
    page.locator('#sections a[href="#profiles"]').click()
    expect(page.locator('[data-saved-check]').first).to_contain_text("失敗")
    expect(page.locator(".ops-progress")).to_be_hidden()
    job.update(run_id="next", state="cancelled", results=[])
    page.locator('#sections a[href="#resources"]').click()
    page.locator('#sections a[href="#profiles"]').click()
    expect(page.locator(".ops-progress")).to_contain_text("中止しました")
    expect(page.get_by_role("button", name="結果を閉じる")).to_be_visible()


def test_azure_diagnosis_identifies_the_saved_deployment_even_while_editing(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    endpoint = "https://sample.example.com/openai/v1"
    config = {"revision": "sample", "uses": [], "image": {"openai": True},
              "cloud_endpoint": {"kind": "azure", "base_url": endpoint},
              "connections": {"cloud": {"name": "クラウド", "models": [{"name": "sample-east", "chat": True}]}},
              "checks": {"cloud": {"sample-east": "ng"}},
              "check_diagnostics": {"cloud": {"sample-east": [
                  {"checks": "回答・道具・画像", "title": "DeploymentNotFound", "hint": "デプロイ名を確認"}]}}}
    page.route("**/admin/ai", lambda route: route.fulfill(json=config))
    page.goto(f"{web_base_url}/admin.html#profiles")
    row = page.locator('form[data-model="sample-east"]')
    row.get_by_label("デプロイ名", exact=True).fill("sample-west")
    details = row.locator(".ai-diagnosis")
    details.locator("summary").click()
    expect(details).to_contain_text(endpoint)
    expect(details).to_contain_text("sample-east")
    expect(details).not_to_contain_text("sample-west")


@pytest.mark.slow
def test_model_lists_stay_separate_across_save_and_remove(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    local = "http://localhost:11434"
    config = {"revision": "sample", "uses": [], "image": {"openai": True, "ollama": True},
              "cloud_endpoint": {"kind": "azure", "base_url": "https://sample.example.com/openai/v1"},
              "connections": {"cloud": {"name": "クラウド", "models": []}, local: {"name": "ローカル", "models": []}}}
    lists = {"cloud": ["a", "b"], local: ["a", "c"]}
    requests, prompts = [], []

    def registry(route):
        if route.request.method == "PUT":
            config["connections"] = route.request.post_data_json["connections"]
            return route.fulfill(json={"ok": True})
        route.fulfill(json=config)

    def fetch(route):
        body = route.request.post_data_json
        requests.append(body)
        route.fulfill(json={"ok": True, "models": lists[body["connection"]]})

    page.route("**/admin/ai", registry)
    page.route("**/admin/ai/models", fetch)
    page.on("dialog", lambda d: (prompts.append(d.message), d.accept()))
    page.goto(f"{web_base_url}/admin.html#profiles")
    expect(page.locator("#screen")).to_contain_text(config["cloud_endpoint"]["base_url"])
    cloud = page.locator('form[data-addr="cloud"][data-model=""]')
    other = page.locator(f'form[data-addr="{local}"][data-model=""]')
    candidates = cloud.get_by_label("取得した候補", exact=True)
    for form in (cloud, other):
        form.get_by_role("button", name="一覧を取得").click()
        expect(form.get_by_label("取得した候補", exact=True)).to_be_visible()
    assert not prompts
    expect(cloud).to_contain_text("候補はモデル名")
    expect(other).not_to_contain_text("デプロイ名")
    candidates.select_option("a")
    expect(cloud.get_by_label("デプロイ名", exact=True)).to_have_value("a")
    cloud.locator('[name="chat"]').check()
    cloud.get_by_role("button", name="登録", exact=True).click()
    expect(candidates.locator("option")).to_have_text(["候補を選択（1件）", "b"])
    expect(other.get_by_label("取得した候補", exact=True).locator("option")).to_have_text(["候補を選択（2件）", "a", "c"])
    page.get_by_role("button", name="登録解除").click()
    expect(candidates.locator("option")).to_have_text(["候補を選択（2件）", "a", "b"])
    assert [r["connection"] for r in requests] == ["cloud", local] and all(r["approved"] for r in requests)
    assert len(prompts) == 1 and "登録を解除" in prompts[0]
    lists["cloud"] = ["new"]
    cloud.get_by_role("button", name="一覧を取得").click()
    expect(candidates.locator("option")).to_have_text(["候補を選択（1件）", "new"])
    page.route("**/admin/ai/models", lambda r: r.fulfill(status=422, json={"detail": "取得失敗"}))
    cloud.get_by_role("button", name="一覧を取得").click()
    expect(cloud.locator("output")).to_contain_text("取得失敗")
    expect(candidates.locator("option")).to_have_text(["候補を選択（1件）", "new"])


def test_remove_connection_shows_impact_and_blocks_active_rows(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    local = "http://localhost:11439"
    config = {"cloud_endpoint": {"kind": "azure", "base_url": "https://sample.example.com/openai/v1"},
              "connections": {"cloud": {"name": "試験用", "models": []}, local: {"name": "社内", "models": []}},
              "removals": {"cloud": {"revision": "test", "message": "中央 API キーを削除します。"},
                           local: {"reason": "埋め込みに別の接続先を選んでください。"}}}
    calls, prompts = [], []

    def remove(route):
        calls.append(route.request.post_data_json)
        del config["connections"]["cloud"]
        route.fulfill(json={"ok": True})

    page.route("**/admin/ai", lambda route: route.fulfill(json=config))
    page.route("**/admin/ai/connections/remove", remove)
    page.goto(f"{web_base_url}/admin.html#connections")
    row = page.locator(f'form[data-addr="{local}"]')
    expect(row.get_by_role("button", name="削除")).to_be_disabled()
    expect(row).to_contain_text("埋め込みに別の接続先")
    delete = page.locator('form[data-addr="cloud"]').get_by_role("button", name="削除")
    page.once("dialog", lambda d: (prompts.append(d.message), d.dismiss()))
    delete.click()
    assert "中央 API キー" in prompts[0] and "sample.example.com" in prompts[0] and not calls
    page.once("dialog", lambda d: d.accept())
    delete.click()
    expect(delete).to_have_count(0)
    assert calls == [{"connection": "cloud", "revision": "test", "approved": True}]


def test_resource_revisit_reuses_sample_but_keeps_manual_and_periodic_refresh(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    calls = []

    def sample(route):
        calls.append(True)
        if len(calls) == 4:
            return route.fulfill(status=503, json={"detail": "計測失敗"})
        route.fulfill(json={"at": "2026-01-01T00:00:00Z", "server": {"swap_io": {}},
                            "app": {"cpu_pct": len(calls)}, "processes": [], "workers": []})

    page.clock.install()
    page.route("**/admin/ops/resources", sample)
    page.goto(f"{web_base_url}/admin.html#resources")
    screen = page.locator("#screen")
    expect(screen).to_contain_text("CPU 1 %")
    page.locator('#sections a[href="#connections"]').click()
    expect(screen).to_contain_text("クラウドの接続先を保存")
    page.locator('#sections a[href="#resources"]').click()
    expect(screen).to_contain_text("CPU 1 %")
    refresh = screen.get_by_role("button", name="今すぐ更新")
    refresh.click()
    expect(screen).to_contain_text("CPU 2 %")
    page.clock.fast_forward(31000)
    expect(screen).to_contain_text("CPU 3 %")
    refresh.click()
    expect(screen).to_contain_text("計測失敗")
    expect(screen).to_contain_text("表示中の値は")
    expect(screen).to_contain_text("CPU 3 %")
    assert len(calls) == 4


def test_legacy_local_chat_can_be_removed_separately(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    local, name = "http://localhost:11434", "cloud-demo"
    row = {"name": name, "chat": True}
    config = {"revision": "sample", "legacy_ollama": [local, name], "chat_default_legacy": True,
              "chat_default": [local, name], "image": {}, "cloud_endpoint": {"kind": "openai", "base_url": ""},
              "uses": [["cloud", name, "chat", "接続先の標準モデル（Codex）"], [local, "embed-demo", "embed", "埋め込み"]],
              "connections": {"cloud": {"name": "クラウド", "models": [row]},
                              local: {"name": "Ollama", "models": [row, {"name": "embed-demo", "embed": True}]}}}

    def registry(route):
        if route.request.method == "PUT":
            config["connections"] = route.request.post_data_json["connections"]
            return route.fulfill(json={"ok": True})
        route.fulfill(json=config)

    page.route("**/admin/ai", registry)
    page.on("dialog", lambda d: d.accept())
    page.goto(f"{web_base_url}/admin.html#profiles")
    old = page.locator(f'form[data-addr="{local}"][data-model="{name}"]')
    expect(old.locator('[name="chat"]')).to_be_enabled()
    page.get_by_role("button", name="登録解除").click()
    expect(old).to_have_count(0)
    page.reload()
    expect(page.locator('form[data-addr="cloud"][data-model="cloud-demo"] [name="chat"]')).to_be_disabled()
    expect(page.locator('form[data-model="embed-demo"] [name="embed"]')).to_be_disabled()
    expect(old).to_have_count(0)


def test_disabled_tool_is_excluded_from_batch_and_can_be_restored(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    tool = {"id": "tools.mmdc", "label": "Mermaid CLI", "group": "機能別", "path": "tools", "enabled": True}
    sent = []

    def switch(route):
        body = route.request.post_data_json
        assert body["name"] == "mmdc"
        tool["enabled"] = body["enabled"]
        route.fulfill(json={"enabled": tool["enabled"]})

    def start(route):
        sent.append(route.request.post_data_json["ids"])
        route.fulfill(status=202, json=_run("system", 1, [], state="completed"))

    page.route("**/admin/ops/checks", lambda route: route.fulfill(json={"checks": [
        tool, {"id": "api.postgres", "label": "DB", "group": "機能別", "path": "api"}], "history": []}))
    page.route("**/admin/ops/tools", switch)
    page.route("**/admin/ops/checks?background=true", start)
    page.goto(f"{web_base_url}/admin.html#checks")
    page.on("dialog", lambda d: d.accept())
    group = page.locator(".ops-group").filter(has_text="Mermaid CLI")
    group.locator("summary strong").click()
    box = group.get_by_role("checkbox", name="Mermaid CLI")
    expect(box).to_be_enabled()
    expect(page.get_by_role("button", name="無効にする")).to_have_count(0)
    page.locator('#sections a[href="#tool-settings"]').click()
    card = page.get_by_role("region", name="Mermaid CLI")
    card.get_by_role("button", name="無効にする").click()
    expect(card.get_by_role("button", name="動作確認")).to_be_disabled()
    page.reload()
    expect(card.get_by_role("button", name="動作確認")).to_be_disabled()
    page.locator('#sections a[href="#checks"]').click()
    group.locator("summary strong").click()
    expect(box).to_be_disabled()
    page.get_by_role("button", name="すべて実行").click()
    expect(page.locator(".ops-progress")).to_be_visible()
    assert sent == [["api.postgres"]]
    page.locator('#sections a[href="#tool-settings"]').click()
    card.get_by_role("button", name="有効にする").click()
    expect(card.get_by_role("button", name="動作確認")).to_be_enabled()


@pytest.mark.slow
def test_tool_check_returns_to_its_row_and_keeps_failure(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    jobs = {"system": None}
    sent, history = [], []
    tools = [{"path": "tools", "group": "機能別", "id": "tools." + name, "label": name, "enabled": True}
             for name in ("mmdc", "dot")]

    def start(route):
        sent.append(route.request.post_data_json)
        jobs["system"] = _run("system", 1, [], tool_id="tools.mmdc", current="mmdc")
        route.fulfill(status=202, json=jobs["system"])

    page.route("**/admin/ops/background", lambda r: r.fulfill(json=jobs))
    page.route("**/admin/ops/checks", lambda r: r.fulfill(json={"checks": tools, "history": history}))
    page.route("**/admin/ops/checks?background=true", start)
    page.goto(f"{web_base_url}/admin.html#tool-settings")
    card = page.get_by_role("region", name="mmdc")
    card.get_by_role("button", name="動作確認").click()
    expect(card.get_by_role("progressbar")).to_be_visible()
    expect(page.get_by_role("region", name="dot").get_by_role("button", name="動作確認")).to_be_disabled()
    page.locator('#sections a[href="#resources"]').click()
    link = page.locator('#admin-background a[href="#tool-settings"]')
    expect(link).to_contain_text("実行中")
    result = {"id": "tools.mmdc", "label": "mmdc", "status": "ng", "elapsed_ms": 12, "reason": "描画失敗"}
    jobs["system"].update(state="completed", current=None, results=[result])
    history.append({**jobs["system"], "conditions": {"source": "system"}})
    expect(link).to_contain_text("失敗")
    link.click()
    expect(card.get_by_text("描画失敗", exact=True)).to_have_count(1)
    expect(card).not_to_contain_text("前回の確認")
    expect(card.get_by_text("失敗", exact=True)).to_have_css("white-space", "nowrap")
    card.get_by_role("button", name="結果を閉じる").click()
    expect(card).to_contain_text("前回の確認")
    expect(card.get_by_text("描画失敗", exact=True)).to_be_visible()
    expect(page.get_by_role("region", name="dot")).not_to_contain_text("描画失敗")
    assert sent == [{"ids": ["tools.mmdc"], "include_paid": False}]


def test_checks_revisit_can_run_while_history_refresh_is_stalled(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    sent, held = [], []
    check = {"id": "api.postgres", "label": "DB", "group": "機能別", "path": "api"}
    history = []

    def start(route):
        sent.append(route.request.post_data_json)
        job = _run("system", 1, [{"id": check["id"], "label": "DB", "status": "ok", "elapsed_ms": 10}],
                   state="completed", conditions={"source": "system"}, run_id=str(len(sent)))
        history.append(job)
        route.fulfill(status=202, json=job)

    page.route("**/admin/ops/checks", lambda r: r.fulfill(json={"checks": [check], "history": history}))
    page.route("**/admin/ops/checks?background=true", start)
    page.goto(f"{web_base_url}/admin.html#checks")
    page.on("dialog", lambda d: d.accept())
    run = page.get_by_role("button", name="すべて実行")
    run.click()
    expect(page.locator("#screen details > summary:has(> strong[data-outcome])").first).to_contain_text("成功")
    page.locator('#sections a[href="#resources"]').click()
    page.route("**/admin/ops/checks", lambda r: held.append(r), times=1)
    page.locator('#sections a[href="#checks"]').click()
    expect(run).to_be_enabled()
    run.click()
    expect(page.locator("#screen details > summary:has(> strong[data-outcome])")).to_have_count(2)
    held[0].fulfill(json={"checks": [], "history": []})
    expect(run).to_be_enabled()
    assert len(sent) == 2


def test_search_failure_stages_in_progress_and_history(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    row = {"id": "mcp.tools_graph", "label": "つながりの検索", "status": "ng", "elapsed_ms": 10,
           "stages": [{"label": "Neo4j への接続", "status": "ok", "detail": "応答あり"},
                      {"label": "グラフ", "status": "ng", "detail": "公開世代にノードがありません。"}]}
    job = _run("system", 1, [row], state="completed", conditions={"source": "system"})
    page.route("**/admin/ops/background", lambda r: r.fulfill(json={"system": job}))
    page.route("**/admin/ops/checks", lambda r: r.fulfill(json={"checks": [], "history": [job]}))
    page.goto(f"{web_base_url}/admin.html#checks")
    expect(page.locator(".ops-progress .ops-stages")).to_contain_text("公開世代にノード")
    page.locator(".ops-progress").get_by_role("button", name="結果を閉じる").click()
    page.locator("#screen details > summary").filter(has_text="sample").first.click()
    expect(page.locator("#screen .ops-stages:visible")).to_contain_text("Neo4j への接続")


@pytest.mark.slow
def test_batch_completion_remains_visible_on_tool_settings(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    job = _run("system", 1, [])
    page.route("**/admin/ops/background", lambda r: r.fulfill(json={"system": job}))
    page.route("**/admin/ops/checks", lambda r: r.fulfill(json={"checks": [], "history": []}))
    page.goto(f"{web_base_url}/admin.html#checks")
    expect(page.get_by_role("progressbar")).to_be_visible()
    page.locator('#sections a[href="#tool-settings"]').click()
    panel = page.locator(".ops-progress")
    expect(panel.get_by_role("progressbar")).to_be_visible()
    job.update(state="completed", results=[{"id": "api.sample", "status": "ng", "elapsed_ms": 12,
                                          "label": "接続確認", "reason": "接続失敗"}])
    expect(panel).to_contain_text("接続失敗")
    expect(panel).to_be_visible()
    panel.get_by_role("button", name="結果を閉じる").click()
    expect(panel).to_be_hidden()
