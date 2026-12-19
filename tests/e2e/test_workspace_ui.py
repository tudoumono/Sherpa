from __future__ import annotations

from mock_api import install_api_mocks


def test_workspace_upload_filter_and_delete_flow(page, web_base_url, tmp_path):
    from playwright.sync_api import expect

    records = install_api_mocks(page)
    page.on("dialog", lambda dialog: dialog.accept())
    page.goto(f"{web_base_url}/workspace.html")

    expect(page.locator("#file-list")).to_contain_text("onboarding.md")
    expect(page.locator("#file-count")).to_have_text("2 件")
    expect(page.locator(".notice").first).to_contain_text("社内資料")

    upload = tmp_path / "memo.md"
    upload.write_text("TAX-RATE は消費税率の個人メモです。\n", encoding="utf-8")
    page.locator("#file-input").set_input_files(str(upload))

    expect(page.locator("#upload-msg")).to_contain_text("アップロード完了: memo.md")
    expect(page.locator("#file-list")).to_contain_text("memo.md")
    assert records["workspace_uploads"][-1]["filename"] == "memo.md"

    page.locator("#filter").fill("．ＣＳＶ")
    expect(page.locator("#file-count")).to_have_text("1 / 3 件")
    expect(page.locator("#file-list")).to_contain_text("notes/tax.csv")
    expect(page.locator("#file-list")).not_to_contain_text("memo.md")
    page.locator("#filter").fill("")

    page.locator("[data-fileid='501']").click()
    expect(page.locator("#file-list")).not_to_contain_text("onboarding.md")
    assert records["workspace_delete"][-1] == 501


def test_workspace_delete_with_physical_failure_is_not_reported_as_deleted(page, web_base_url):
    from playwright.sync_api import expect

    install_api_mocks(page)
    page.on("dialog", lambda dialog: dialog.accept())
    page.route("**/workspace/files/501", lambda route: route.fulfill(
        status=200, content_type="application/json",
        body='{"ok": false, "id": 501, "rel_path": "onboarding.md", "physical_deleted": false}')
        if route.request.method == "DELETE" else route.fallback())
    page.goto(f"{web_base_url}/workspace.html")

    page.locator("[data-fileid='501']").click()
    expect(page.locator("#toast")).to_contain_text("ファイル本体を消せませんでした")
    expect(page.locator("#toast")).not_to_have_text("削除しました")


def test_workspace_origin_sort_and_download(page, web_base_url):
    from playwright.sync_api import expect

    install_api_mocks(page)
    page.route("**/workspace/files", lambda route: route.fulfill(json={"files": [
        {"id": 10, "rel_path": "資料.txt", "origin": "ai", "size_bytes": 9,
         "created_at": "2026-07-02T12:00:00+09:00", "expires_at": None},
        {"id": 20, "rel_path": "一覧.txt", "size_bytes": 100,
         "created_at": "2026-07-02T04:00:00Z", "expires_at": "2026-07-30T00:00:00Z"},
    ]}))
    page.goto(f"{web_base_url}/workspace.html")
    first = page.locator("#file-list tbody tr").first
    expect(first).to_contain_text("不明")
    for key in ("size", "name", "origin", "created", "expires"):
        button = page.locator(f'[data-sort="{key}"]')
        button.click()
        expect(page.locator('th[aria-sort="ascending"] button')).to_have_attribute("data-sort", key)
        if key in ("size", "created"):
            expect(first).to_contain_text("AIが作成")
            expect(first.locator("a")).to_have_attribute("href", "/workspace/files/10/download")
        button.click()
        expect(page.locator('th[aria-sort="descending"] button')).to_have_attribute("data-sort", key)


def test_workspace_long_names_and_filtered_count(page, web_base_url):
    from playwright.sync_api import expect

    install_api_mocks(page)
    files = [{"id": i, "rel_path": "日本語資料" * 12 + f"-{i}.PDF", "size_bytes": i,
              "created_at": "2026-07-02T04:00:00Z", "origin": "upload"} for i in range(250)]
    page.route("**/workspace/files", lambda route: route.fulfill(json={"files": files}))
    page.goto(f"{web_base_url}/workspace.html")
    expect(page.locator("#file-count")).to_have_text("250 件")
    page.locator("#filter").fill("－２４９．ｐｄｆ")
    expect(page.locator("#file-count")).to_have_text("1 / 250 件")
    expect(page.locator("#file-list tbody tr")).to_contain_text(files[-1]["rel_path"])
