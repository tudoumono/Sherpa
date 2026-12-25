"""段階別の動作確認と履歴の再表示。"""
import pytest

from test_admin_console_ui import _install_console, _run


def test_tool_stages_survive_close_and_reopen(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    item = {"path": "tools", "group": "機能別", "id": "tools.mmdc", "label": "Mermaid CLI", "enabled": True}
    failure = "描画用のブラウザが見つかりません。"
    row = {**item, "status": "ng", "reason": failure, "elapsed_ms": 15, "stages": [
        {"label": "導入", "status": "ok", "detail": "実行ファイルあり"},
        {"label": "Chromium", "status": "ng", "detail": failure},
        {"label": "描画", "status": "skipped", "detail": "確認していません。"}]}
    job = _run("system", 1, [row], tool_id=item["id"], state="completed", conditions={"source": "system"})
    page.route("**/admin/ops/background", lambda r: r.fulfill(json={"system": job}))
    page.route("**/admin/ops/checks", lambda r: r.fulfill(json={"checks": [item], "history": [job]}))
    page.goto(f"{web_base_url}/admin.html#tool-settings")
    card = page.get_by_role("region", name="Mermaid CLI")
    expect(card.locator(".ops-stages [data-outcome]")).to_have_text(["成功", "失敗", "未実施"])
    expect(card.get_by_text(failure, exact=True)).to_have_count(1)
    card.get_by_role("button", name="結果を閉じる").click()
    expect(card.locator(".ops-stages")).to_be_hidden()
    card.locator("summary").click()
    expect(card.locator(".ops-stages")).to_be_visible()
    expect(card.get_by_text(failure, exact=True)).to_have_count(1)


def test_saved_model_displays_successful_stages(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    config = {"revision": "sample", "uses": [], "image": {"openai": True},
              "cloud_endpoint": {"kind": "openai", "base_url": "https://example.invalid/v1"},
              "connections": {"cloud": {"name": "クラウド", "models": [{"name": "sample", "chat": True}]}},
              "checks": {"cloud": {"sample": "ok"}},
              "check_stages": {"cloud": {"sample": [{"label": "回答", "stages": [
                  {"label": "AI の応答", "status": "ok", "detail": "回答を受信しました。"}]}]}}}
    page.route("**/admin/ai", lambda r: r.fulfill(json=config))
    page.goto(f"{web_base_url}/admin.html#profiles")
    details = page.locator('form[data-model="sample"] .ai-diagnosis')
    details.locator("summary").click()
    expect(details.locator(".ops-stages")).to_contain_text("回答を受信しました。")


def test_check_groups_keep_individual_selection_and_omit_disabled(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    items = [{"id": name, "label": name, "path": name.split(".")[0], "group": "機能別",
              "enabled": name != "tools.dot"} for name in ("mcp.tools_read", "tools.mmdc", "tools.dot")]
    page.route("**/admin/ops/background", lambda r: r.fulfill(json={"system": None}))
    page.route("**/admin/ops/checks", lambda r: r.fulfill(json={"checks": items, "history": []}))
    page.goto(f"{web_base_url}/admin.html#checks")
    groups = page.locator(".ops-group")
    expect(groups).to_have_count(2)
    groups.first.get_by_role("checkbox").check()
    groups.last.locator("summary").click()
    groups.last.get_by_role("button", name="全選択").click()
    expect(groups.last.locator("summary")).to_contain_text("選択中 1件")
    expect(page.get_by_role("button", name="選択した 2 件を確認")).to_be_visible()
    expect(groups.last.get_by_role("checkbox", name="tools.dot")).not_to_be_checked()
    groups.last.get_by_role("button", name="選択解除").click()
    expect(groups.first.get_by_role("checkbox")).to_be_checked()


def test_service_group_selection_is_exact(page, web_base_url):
    from playwright.sync_api import expect
    from sherpa import ops_checks

    _install_console(page)
    items = [i for i in ops_checks.catalog() if i["group"] == "機能別"]
    page.route("**/admin/ops/background", lambda r: r.fulfill(json={"system": None}))
    page.route("**/admin/ops/checks", lambda r: r.fulfill(json={"checks": items, "history": []}))
    page.goto(f"{web_base_url}/admin.html#checks")
    page.set_viewport_size({"width": 1180, "height": 620})
    groups = page.locator(".ops-group")
    expect(groups).to_have_count(10)
    expect(page.locator(".ops-group input")).to_have_count(len(items))
    page.get_by_role("button", name="表示中をすべて選択").click()
    expect(page.locator(".ops-group input:checked")).to_have_count(len(items))
    neo = groups.filter(has_text="Neo4j")
    neo.get_by_role("button", name="このグループだけ").click()
    expect(neo.locator('input[data-item="mcp.sample_graph"]:checked')).to_have_count(1)
    expect(page.locator(".ops-group input:checked")).to_have_count(5)
    expect(neo.locator("input:checked")).to_have_count(5)
    groups.last.locator("summary strong").click()
    groups.last.get_by_role("checkbox").last.scroll_into_view_if_needed()
    expect(page.get_by_role("button", name="選択した 5 件を確認")).to_be_in_viewport()
    expect(page.get_by_role("checkbox", name="有料の経路を含める")).to_be_in_viewport()
    groups.first.get_by_role("button", name="全選択").click()
    expect(page.locator(".ops-group input:checked")).to_have_count(9)
    page.get_by_role("button", name="選択をすべて解除").click()
    expect(page.locator(".ops-group input:checked")).to_have_count(0)


def test_ocr_probe_selection_and_results_are_separate_from_worker_status(page, web_base_url):
    from playwright.sync_api import expect
    from sherpa import ops_checks

    _install_console(page)
    items = ops_checks.select_items(["worker.ocr", "ocr.image", "ocr.pdf"])
    result = {"id": "ocr.pdf", "status": "incomplete", "reason": "結果を受信できませんでした。",
              "stages": [{"label": "結果の受信", "status": "incomplete", "detail": "返答なし"}]}
    job = _run("system", 1, [result], state="completed", conditions={"source": "system"})
    page.route("**/admin/ops/background", lambda r: r.fulfill(json={"system": None}))
    page.route("**/admin/ops/checks", lambda r: r.fulfill(json={"checks": items, "history": [job]}))
    page.goto(f"{web_base_url}/admin.html#checks")
    group = page.locator(".ops-group").filter(has_text="文字認識")
    expect(group).to_contain_text("pdf_page_ocr")
    group.locator('[id="check-ocr.pdf"]').check()
    expect(group.locator("input:checked")).to_have_count(1)
    expect(group.locator('[id="check-worker.ocr"]')).not_to_be_checked()
    expect(group.locator('[id="check-ocr.image"]')).not_to_be_checked()
    expect(group.locator(".ops-diagnostic summary")).to_contain_text("結果の受信で未完了")


def test_fold_running_system_results_and_close_when_done(page, web_base_url):
    from playwright.sync_api import expect

    _install_console(page)
    item = {"id": "api.postgres", "label": "接続確認", "group": "機能別", "path": "api", "may_charge": False}
    result = {**item, "status": "ok", "elapsed_ms": 12}
    run = _run("system", 3, [result], current="確認中", conditions={"source": "system"})
    page.route("**/admin/ops/background", lambda r: r.fulfill(json={"system": run}))
    page.route("**/admin/ops/checks", lambda r: r.fulfill(json={"checks": [item], "history": []}))
    page.goto(f"{web_base_url}/admin.html#checks")
    panel = page.locator(".ops-progress")
    panel.get_by_role("button", name="結果を折りたたむ").click()
    expect(panel.locator("table")).to_be_hidden()
    expect(panel.get_by_role("button", name="結果を閉じる")).to_have_count(0)
    expect(panel.get_by_role("button", name="中止する")).to_be_visible()
    run["results"].append(result)
    expect(panel).to_contain_text("2 / 3 件")
    expect(panel.locator("table")).to_be_hidden()
    panel.get_by_role("button", name="結果を開く").click()
    expect(panel.locator("table")).to_be_visible()
    panel.get_by_role("button", name="結果を折りたたむ").click()
    run["results"].append(result)
    run.update(state="completed", current=None)
    expect(panel.get_by_role("button", name="結果を閉じる")).to_be_visible()
    expect(panel.locator("table")).to_be_hidden()
    panel.get_by_role("button", name="結果を閉じる").click()
    expect(panel).to_be_hidden()


@pytest.mark.slow
def test_failed_checks_csv_and_live_filter(page, web_base_url):
    import csv
    import json
    from playwright.sync_api import expect

    _install_console(page)
    rows = [{"id": "api." + state, "label": state, "status": state, "elapsed_ms": 7}
            for state in ("ok", "incomplete", "skipped")]
    job = _run("system", 4, rows, conditions={"source": "system"})
    page.route("**/admin/ops/background", lambda r: r.fulfill(json={"system": job}))
    page.route("**/admin/ops/checks", lambda r: r.fulfill(json={"checks": [], "history": [job]}))
    page.goto(f"{web_base_url}/admin.html#checks")
    panel = page.locator(".ops-progress")
    only = panel.get_by_role("checkbox", name="失敗のみ")
    only.check()
    expect(panel).to_contain_text("失敗した項目はありません。")
    expect(panel).to_contain_text("未完了 1件")
    expect(panel.get_by_role("button", name="表示結果を CSV で保存")).to_be_disabled()
    rows.append({"id": "api.check", "label": "接続", "status": "ng", "elapsed_ms": 12, "failed_stage": "応答",
                 "reason": ' =1+1,"失敗"\r\n次行', "host": "hidden.invalid", "route": "hidden-route",
                 "stages": [{"label": "送信", "status": "ok", "detail": "送信済み"},
                            {"label": "応答", "status": "ng", "detail": "@失敗"}]})
    job.update(state="completed")
    expect(panel.get_by_role("button", name="結果を閉じる")).to_be_visible()
    expect(only).to_be_checked()
    expect(page.locator("#screen details > summary").filter(has_text="sample").first).to_contain_text("失敗 1件")
    summary = page.locator("#screen details > summary").filter(has_text="sample").first
    summary.click()
    history = summary.locator("..")
    history.get_by_role("checkbox", name="失敗のみ").check()
    expect(history.get_by_role("button", name="選択結果を JSON で保存")).to_be_visible()
    with page.expect_download() as saved:
        history.get_by_role("button", name="選択結果を JSON で保存").click()
    assert json.loads(saved.value.path().read_text())["results"] == rows[-1:]
    for area in (panel, history):
        expect(area.locator("table:visible tbody tr")).to_have_count(1)
        assert area.locator(".ops-diagnostic:visible").bounding_box()["width"] > 320
        with page.expect_download() as download:
            area.get_by_role("button", name="表示結果を CSV で保存").click()
        raw = download.value.path().read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf") and raw.count(b"\r\n") == 3 and b"hidden" not in raw
        first, second = csv.DictReader(raw.decode("utf-8-sig").splitlines())
        assert first["理由"] == """' =1+1,"失敗" 次行"""
        assert first["確認 ID"] == second["確認 ID"] == "api.check"
        assert first["段階の結果"] == "成功" and second["段階の結果"] == "失敗"
        assert second["詳細"] == "'@失敗" and second["所要時間（ミリ秒）"] == "12"
        area.get_by_role("checkbox", name="失敗のみ").uncheck()
        expect(area.locator("table:visible tbody tr")).to_have_count(4)


def test_failed_run_without_items_keeps_history_download(page, web_base_url):
    import json
    from playwright.sync_api import expect

    _install_console(page)
    job = _run("system", 1, [], state="failed", conditions={"source": "system"})
    page.route("**/admin/ops/checks", lambda r: r.fulfill(json={"checks": [], "history": [job]}))
    page.goto(f"{web_base_url}/admin.html#checks")
    page.locator("#screen details > summary").filter(has_text="sample").first.click()
    expect(page.get_by_role("button", name="表示結果を CSV で保存")).to_be_disabled()
    with page.expect_download() as download:
        page.get_by_role("button", name="選択結果を JSON で保存").click()
    assert json.loads(download.value.path().read_text()) == job
