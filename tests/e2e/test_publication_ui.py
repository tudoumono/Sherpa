"""管理画面の公開操作。サーバーの確認値をそのまま渡し、公開先と待機側を混同しない。"""
import pytest
from playwright.sync_api import expect

from mock_api import install_api_mocks


def _setup(page, **updates):
    install_api_mocks(page)
    page.route("**/worlds/w1/graph-rebuild", lambda r: r.fulfill(json=dict(status="idle")))
    shared = dict(provider="Ollama", model="sample", dimensions=1024, documents=14, errors=0, missing=0,
                  bytes=2000, cache_bytes=300, status="ready")
    state = dict(world="w1", live=dict(shared, slot="A", id="one"),
                 standby=dict(shared, slot="B", id="two"), mode="important",
                 free_bytes=8000, required_bytes=6000, shared_bytes=200, changes={},
                 blocked=[], busy=False, token="confirmation")
    state.update(updates)
    sent = []

    def handle(route):
        if route.request.method == "POST":
            req = route.request.post_data_json
            sent.append(req)
            if req["action"] == "search":
                route.fulfill(json=dict(results=[dict(path=req["slot"] + ".txt", text="<i>比較</i>")], elapsed_ms=2))
                return
            if req["action"] == "switch":
                state["live"], state["standby"] = state["standby"], state["live"]
            if req["action"] == "mode":
                state["mode"] = req["mode"]
        route.fulfill(json=state)

    page.route("**/admin/publication/w1*", handle)
    return sent


def _folders(page, web_base_url):
    page.goto(web_base_url + "/ingest.html?embed=1&section=folders")
    page.locator("#tabbtn-publication").click()
    expect(page.locator("#tab-publication table")).to_be_visible()


def test_compare_then_switch(page, web_base_url):
    sent = _setup(page)
    _folders(page, web_base_url)
    page.get_by_label("検索語", exact=True).fill("比較")
    page.get_by_role("button", name="公開中と比較").click()
    expect(page.locator(".pub-hit")).to_have_count(2)
    expect(page.locator(".pub-hit i")).to_have_count(0)
    assert [r["slot"] for r in sent] == ["A", "B"]
    expect(page.locator('a[href*="candidate=two"]')).to_be_visible()
    page.once("dialog", lambda d: d.dismiss())
    page.locator('[data-pub="switch"]').click()
    assert len(sent) == 2
    page.once("dialog", lambda d: d.accept())
    page.locator('[data-pub="switch"]').click()
    expect(page.locator('a[href*="candidate=one"]')).to_be_visible()
    assert sent[-1] == {"action": "switch", "token": "confirmation"}


def test_no_switch_before_refresh_and_no_build_without_space(page, web_base_url):
    _setup(page, free_bytes=1, changes={"modified": ["file"]})
    _folders(page, web_base_url)
    expect(page.locator('[data-pub="switch"]')).to_be_disabled()
    expect(page.locator('[data-pub="build"]')).to_be_disabled()
    expect(page.locator('[data-pub="delete"]')).to_have_count(1)
    expect(page.locator('[data-pub="refresh"]')).to_be_disabled()


def test_refresh_does_not_switch(page, web_base_url):
    sent = _setup(page, changes={"modified": ["file"]})
    _folders(page, web_base_url)
    expect(page.locator('[data-pub="switch"]')).to_be_disabled()
    page.once("dialog", lambda d: d.accept())
    page.locator('[data-pub="refresh"]').click()
    expect(page.locator("#tab-publication")).to_contain_text("操作を受け付けました")
    assert sent == [{"action": "refresh", "token": "confirmation"}]


def test_standby_replacement_requires_confirmation(page, web_base_url):
    sent = _setup(page)
    _folders(page, web_base_url)
    prompts = []
    page.on("dialog", lambda d: (prompts.append(d.message), d.accept()))
    page.locator('[data-pub="build"]').click()
    expect(page.locator("#tab-publication")).to_contain_text("操作を受け付けました")
    assert "上書き" in prompts[0]
    assert sent == [{"action": "build", "token": "confirmation", "overwrite": True}]


def test_mode_is_saved_in_ingest_settings(page, web_base_url):
    sent = _setup(page)
    page.goto(web_base_url + "/admin-settings.html?embed=1&section=ingest-settings#ingest")
    page.locator("#publication-mode select").select_option("manual")
    page.once("dialog", lambda d: d.accept())
    page.locator('[data-pub="mode"]').click()
    expect(page.locator("#publication-mode")).to_contain_text("公開方法を保存しました")
    assert sent == [{"action": "mode", "mode": "manual", "token": "confirmation"}]


def test_recheck_originals_without_starting_ingest(page, web_base_url):
    live = dict(provider="ollama", slot="A", id="one", status="ready", source_recheck_needed=True)
    other = _setup(page, live=live)
    calls = []
    data = dict(status="idle", message="", token="first", slot="A", root_path="/sample", rule_count=1)

    def recheck(route):
        if route.request.method == "POST":
            calls.append(route.request.post_data_json)
            live.update(id="new", source_recheck_needed=False)
            data.update(status="completed", verified=True, files=3, message="同じ資料を取得しました。")
            route.fulfill(status=202, json={**data, "status": "queued", "verified": False})
        else:
            route.fulfill(json=data)

    page.route("**/worlds/w1/source-recheck", recheck)
    page.route("**/worlds/w1/graph-rebuild", lambda r: r.fulfill(json={"status": "idle"}))
    page.goto(web_base_url + "/ingest.html?embed=1&section=folders")
    expect(page.locator("#embed-cost")).to_contain_text("Ollama")
    expect(page.locator("[data-refresh].cost-caution")).to_have_count(0)
    button = page.get_by_role("button", name="原本を再照合")
    expect(button).to_be_enabled()
    page.once("dialog", lambda d: d.dismiss())
    button.click()
    expect(button).to_be_enabled()
    assert not calls
    data.update(token="latest")
    page.once("dialog", lambda d: d.accept())
    button.click()
    out = page.locator("[data-recheck-status]")
    expect(out).to_contain_text("原本の再照合（完了）・MCP全文検索（完了）", timeout=8000)
    expect(button).to_have_count(0)
    assert calls == [{"token": "latest"}] and not other


def test_folder_actions_use_live_embedding_and_separate_repairs(page, web_base_url):
    sent = _setup(page, live=dict(provider="azure", model="example", slot="A", id="one", status="ready"),
                  next=dict(provider="ollama", model="local"))
    requests = []
    page.on("request", lambda r: requests.append(r.url))
    page.goto(web_base_url + "/ingest.html?embed=1&section=folders")
    expect(page.locator("#embed-cost")).to_contain_text("Azure OpenAI")
    expect(page.locator("[data-refresh].cost-caution")).to_have_count(1)
    expect(page.locator(".folder-actions button")).to_have_text(
        ["資料を取り込む", "埋め込みなしで取り込む", "不足分を作成", "ファイル一覧を更新", "グラフのみ再構築"])
    assert not any(url.endswith("/source-recheck") for url in requests)
    expect(page.locator("[data-graph-rebuild]")).to_be_enabled()
    expect(page.locator("[data-rag-rules]")).to_have_count(0)
    assert not sent


def test_infinity_cost_names_provider_and_keeps_caution(page, web_base_url):
    infinity = dict(provider="infinity", model="example", dimensions=1024)
    sent = _setup(page, live=dict(infinity, slot="A", id="one", status="ready"), next=infinity)
    message = "Infinity で埋め込みを作ると料金がかかる場合があります"
    page.goto(web_base_url + "/ingest.html?embed=1&section=folders")
    expect(page.locator("#embed-cost")).to_have_text(message)
    expect(page.locator("[data-refresh].cost-caution")).to_have_count(1)
    page.locator("#tabbtn-publication").click()
    expect(page.locator('[data-pub="build"].cost-caution')).to_have_count(1)
    prompts = []
    page.once("dialog", lambda d: (prompts.append(d.message), d.dismiss()))
    page.locator('[data-pub="build"]').click()
    assert message in prompts[0] and not sent


def test_graph_format_mismatch_only_on_live_slot(page, web_base_url):
    live = dict(provider="ollama", slot="A", id="one", status="ready", graph_format_mismatch=True)
    _setup(page, live=live)
    data = dict(status="idle")

    def graph(route):
        if route.request.method == "POST":
            live.update(graph_format_mismatch=False)
            data.update(request_id=route.request.post_data_json["request_id"], status="incomplete", rebuilt=True, message="確認できません", first=True)
            route.fulfill(status=202, json=dict(status="queued", request_id=data["request_id"]))
        elif data.pop("first", False):
            route.fulfill(status=503, json=dict(detail="一時停止"))
        else:
            route.fulfill(json=data)

    page.route("**/worlds/w1/graph-rebuild", graph)
    page.goto(web_base_url + "/ingest.html?embed=1&section=folders")
    button = page.get_by_role("button", name="グラフのみ再構築")
    expect(button).to_be_enabled()
    expect(page.locator("[data-source-recheck]")).to_have_count(0)
    page.once("dialog", lambda d: d.accept())
    button.click()
    expect(page.locator("[data-graph-status]")).to_contain_text("順番待ち")
    page.locator("#tabbtn-publication").click()
    expect(page.locator("#tab-publication table")).to_be_visible()
    page.locator("#tabbtn-overview").click()
    retry = page.get_by_role("button", name="再構築の状況を再確認")
    expect(retry).to_be_enabled(timeout=8000)
    retry.click()
    expect(page.locator("[data-graph-status]")).to_contain_text("グラフ再構築（完了）・MCP検索（未確認）", timeout=8000)
    expect(button).to_be_enabled()
    expect(page.locator("#graph-tip")).not_to_contain_text("保存形式が古い")


def test_optional_graph_targets_current_slot_only(page, web_base_url):
    sent = _setup(page, live=dict(slot="B", provider="ollama", id="live-b", status="ready"),
                  standby=dict(slot="A", id="other"))
    calls = []

    def graph(route):
        if route.request.method == "POST":
            calls.append(route.request.post_data_json)
        route.fulfill(json=dict(status="completed", rebuilt=True, request_id=calls[0]["request_id"]) if calls else dict(status="idle"))

    page.route("**/worlds/w1/graph-rebuild", graph)
    page.goto(web_base_url + "/ingest.html?embed=1&section=folders")
    expect(page.locator("[data-refresh].cost-caution")).to_have_count(0)
    button = page.locator("[data-graph-rebuild]")
    page.once("dialog", lambda d: d.dismiss())
    button.click()
    assert not calls
    page.once("dialog", lambda d: d.accept())
    button.click()
    expect(page.locator("[data-graph-status]")).to_contain_text("グラフ再構築（完了）")
    assert len(calls) == 1 and calls[0]["current_id"] == "live-b" and not sent


def test_both_mismatches_show_order(page, web_base_url):
    _setup(page, live=dict(slot="A", id="one", status="ready", source_recheck_needed=True,
                           graph_format_mismatch=True))
    idle = dict(status="idle", token="example", slot="A", rule_count=0, root_path="/sample")
    for path in ("graph-rebuild", "source-recheck"):
        page.route("**/worlds/w1/" + path, lambda route: route.fulfill(json=idle))
    page.goto(web_base_url + "/ingest.html?embed=1&section=folders")
    expect(page.locator("[data-recovery] button")).to_have_text(["原本を再照合", "グラフのみ再構築"])
    expect(page.locator("[data-recovery]")).to_contain_text("先に原本を再照合")


@pytest.mark.slow
def test_overview_defers_full_scan_and_shows_live_progress(page, web_base_url):
    _setup(page)
    requests = []
    page.on("request", lambda r: requests.append(r.url))
    pending = []

    def handle(route):
        if "view=progress" in route.request.url:
            route.fulfill(json={"message": "原本を確認中　1,200 / 5,000 件　経過 1分20秒　最終更新 2秒前"})
        else:
            pending.append(route)

    page.route("**/admin/publication/w1?check=*", handle)
    page.goto(web_base_url + "/ingest.html?embed=1&section=folders")
    expect(page.locator("#embed-cost")).to_contain_text("Ollama")
    assert not any("/ingest/preview" in r or "/admin/publication/w1?check=" in r for r in requests)
    page.locator("#tabbtn-publication").click()
    expect(page.locator("#tab-publication")).to_contain_text("1,200 / 5,000 件")
    page.locator("#tabbtn-overview").click()
    page.locator("#tabbtn-publication").click()
    assert len(pending) == 1
    pending[0].fulfill(status=503, json={"detail": "一時停止"})
    expect(page.locator("#tab-publication")).to_contain_text("一時停止")


@pytest.mark.parametrize("legacy", [True, False])
def test_important_removal_from_summary_requires_confirmation(page, web_base_url, legacy):
    sent = _setup(page, live_changes={"major": True, "deleted": ["sample.txt"]})
    if legacy:
        page.route("**/admin/publication/w1?view=summary", lambda r: r.fulfill(json=dict(
            world="w1", live=None, busy=False, mode="important",
            embedding=dict(provider="ollama", model="local", endpoint="embed.example:11434"))))
    page.goto(web_base_url + "/ingest.html?embed=1&section=folders")
    expect(page.locator("#currentcard .publication")).to_contain_text("重要な変更のみ確認")
    if legacy:
        expect(page.locator("[data-embed-target]")).to_contain_text("embed.example:11434")
        expect(page.locator("#currentcard .publication")).to_contain_text("公開記録なし")
    prompts = []
    page.once("dialog", lambda d: (prompts.append(d.message), d.dismiss()))
    page.locator('[data-refresh="w1"]').click()
    expect(page.locator("#tab-publication table")).to_be_visible()
    assert "削除 1 件" in prompts[0] and not sent


def test_running_graph_shows_current_task_instead_of_actions(page, web_base_url):
    live = dict(provider="azure", slot="A", id="example", status="ready", graph_format_mismatch=True)
    _setup(page, live=live)
    page.route("**/worlds/w1/graph-rebuild", lambda r: r.fulfill(json=dict(
        status="running", message="ソースを解析しています　320 / 800 件（この工程の 40%・残り 480 件）　経過 1分12秒　最終更新 2秒前")))
    page.goto(web_base_url + "/ingest.html?embed=1&section=folders")
    expect(page.locator('[data-graph-status][data-recovery-state="running"]')).to_contain_text("実行中")
    expect(page.locator("[data-graph-rebuild]")).to_be_hidden()
    expect(page.locator('[data-refresh="w1"]')).to_be_visible()


@pytest.mark.slow
@pytest.mark.parametrize("lost", [False, True])
def test_graph_retry_never_reuses_previous_success(page, web_base_url, lost):
    _setup(page)
    previous = dict(status="completed", rebuilt=True, request_id="0" * 32)

    def graph(route):
        if route.request.method == "POST":
            if not lost:
                route.abort()
                return
            previous.clear()
            previous.update(status="idle")
            route.fulfill(json=dict(status="queued", request_id=route.request.post_data_json["request_id"]))
        else:
            route.fulfill(json=previous)

    page.route("**/worlds/w1/graph-rebuild", graph)
    page.goto(web_base_url + "/ingest.html?embed=1&section=folders")
    button = page.locator("[data-graph-rebuild]")
    page.once("dialog", lambda d: d.accept())
    button.click()
    if not lost:
        page.get_by_role("button", name="再構築の状況を再確認").click()
    expect(page.locator("[data-graph-status]")).to_contain_text("今回の実行記録を確認できません", timeout=8000)
    expect(button).to_be_enabled()
    expect(button).to_have_text("グラフのみ再構築")


def test_registration_destination_and_current_index(page, web_base_url):
    _setup(page, live=dict(provider="infinity", model="current", endpoint="search.example:8111",
                           slot="A", id="one", status="ready"),
           next=dict(provider="infinity", model="later", endpoint="other.example:8222"))
    page.route("**/worlds", lambda route: route.fulfill(json={
        "worlds": [], "registration_embedding": {"model": "later", "endpoint": "other.example:8222"}
    }), times=1)
    page.goto(web_base_url + "/ingest.html?embed=1&section=folders")
    expect(page.locator("#reg-target")).to_contain_text("other.example:8222")
    expect(page.locator("#reg-target")).to_contain_text("later")
    page.reload()
    expect(page.locator("[data-embed-target]")).to_contain_text("search.example:8111")
    expect(page.locator("[data-embed-target]")).to_contain_text("current")
    expect(page.locator("[data-embed-target]")).not_to_contain_text("later")
