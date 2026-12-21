"""管理画面の最新の全文検索の確認結果からだけ再照合する。"""
import pytest
from playwright.sync_api import expect
from test_admin_console_ui import _install_console, _run


def _open(page, web_base_url, token, resume=False):
    _install_console(page)
    item = dict(id="mcp.tools_es", label="公開中の索引と MCP で同じ資料の本文を確認", group="機能別", path="mcp")
    stages = [
        dict(label="原本の識別情報", status="ok", detail="公開時の記録があります。"),
        dict(label="読み取り条件", status="incomplete", detail="公開時の読み取り条件がありません。"),
        dict(label="原本ごとのハッシュ", status="ok", detail=f"公開時の原本 {5000 if resume else 2:,} 件すべてに記録があります。"),
        dict(label="再照合の可否", status="ok", detail="再照合を実行できます。原本の内容は実行時に確認します。"),
    ]
    row = dict(**item, status="incomplete", stages=stages, elapsed_ms=18)
    job = _run("system", 1, [row], state="completed", conditions={"source": "system"})
    data = dict(checks=[item], history=[job], source_recheck=dict(world="sample", token="before", resume=resume, run_id=job["run_id"]))
    page.route("**/admin/ops/background", lambda r: r.fulfill(json={"system": None}))
    page.route("**/admin/ops/checks", lambda r: r.fulfill(json=data))
    requests = []
    result = dict(status="idle", token=token, slot="B", rule_count=0, root_path="/sample")

    if resume:
        result.update(status="running", message="原本を確認中　1,200 / 5,000 件　経過 1分20秒　最終更新 2秒前")

    def handle(route):
        if route.request.method == "POST":
            requests.append(route.request.post_data_json)
            result.update(status="completed", token="after", verified=True, files=2)
            route.fulfill(status=202, json=dict(status="queued"))
        else:
            route.fulfill(json=result)

    page.route("**/worlds/sample/source-recheck", handle)
    page.goto(web_base_url + "/admin.html#checks")
    page.locator(".ops-group .ops-diagnostic summary").click()
    return requests


@pytest.mark.slow
def test_recheck_from_es_check(page, web_base_url):
    calls = _open(page, web_base_url, "before")
    button = page.get_by_role("button", name="原本を再照合")
    expect(button).to_have_count(1)
    detail = page.locator(".ops-group .ops-check-detail")
    assert detail.bounding_box()["width"] >= page.locator(".ops-group table").bounding_box()["width"] * 0.95
    page.once("dialog", lambda d: d.dismiss())
    button.click()
    expect(button).to_be_enabled()
    assert not calls
    page.once("dialog", lambda d: d.accept())
    button.click()
    expect(page.locator("[data-recheck-status]")).to_contain_text("MCP全文検索（完了）", timeout=8000)
    expect(button).to_be_hidden()
    assert calls == [{"token": "before"}]


def test_stale_check_does_not_submit(page, web_base_url):
    calls = _open(page, web_base_url, "changed")
    page.get_by_role("button", name="原本を再照合").click()
    expect(page.locator("[data-recheck-status]")).to_contain_text("変わりました")
    assert not calls


def test_resume_recheck_progress(page, web_base_url):
    calls = _open(page, web_base_url, "before", resume=True)
    expect(page.locator("[data-recheck-status]")).to_contain_text("1,200 / 5,000 件")
    assert not calls
