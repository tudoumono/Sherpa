"""動作確認の画面で、登録モデルを選んで確認する操作と、絞り込み・前回の結果の表示。"""
import pytest
from playwright.sync_api import expect
from test_admin_console_ui import _install_console, _run

A, B = "http://gpu.invalid:7997", "http://gpu.invalid:7998"
SYSTEM = {"id": "codex.codex_tools", "label": "資料一覧", "group": "総合", "path": "codex", "may_charge": True}
CHECKS = [SYSTEM, {"id": "api.postgres", "label": "DB", "group": "機能別", "path": "api"},
          {"id": "api.neo4j", "label": "グラフ", "group": "機能別", "path": "api"}]


def _target(addr, name, use, in_use=False, enabled=True, assigned=False):
    label = {"embed": "埋め込み", "rerank": "再ランキング"}[use]
    return {"id": "infinity." + use, "connection": addr, "model": "sample", "use": use,
            "label": f"{name} / sample / {label}", "in_use": in_use, "assigned": assigned, "enabled": enabled}


def _row(addr, status, use="embed", **fields):
    return {"id": "infinity." + use, "label": "確認", "status": status, "elapsed_ms": 5,
            "target": {"connection": addr, "model": "sample"}, **fields}


def _open(page, web_base_url, targets, history=(), tab="モデル別"):
    _install_console(page)
    data = {"checks": CHECKS, "models": {"revision": "r1", "targets": targets}, "history": list(history)}
    page.route("**/admin/ops/background", lambda r: r.fulfill(json={"system": None}))
    page.route("**/admin/ops/checks", lambda r: r.fulfill(json=data))
    page.goto(f"{web_base_url}/admin.html#checks")
    page.locator("#screen nav").get_by_role("button", name=tab).click()
    return data


def test_only_selected_and_visible_models_are_sent(page, web_base_url):
    _open(page, web_base_url, [_target(A, "甲", "embed", assigned=True), _target(A, "甲", "rerank"), _target(B, "乙", "embed")])
    sent, prompts = [], []

    def start(route):
        sent.append(route.request.post_data_json)
        route.fulfill(status=202, json=_run("system", 1, [], state="completed"))

    def accept(dialog):
        prompts.append(dialog.message)
        dialog.accept()

    page.route("**/admin/ops/checks?background=true", start)
    page.on("dialog", accept)
    expect(page.locator(".ops-group")).to_have_count(2)
    expect(page.get_by_role("button", name="選択した 1 件を確認")).to_be_enabled()
    expect(page.get_by_role("button", name="使用中・指定済み（1件）")).to_be_visible()
    expect(page.locator(".ops-group").filter(has_text=A)).to_contain_text("指定済み")
    expect(page.locator(".ops-group").filter(has_text=A)).not_to_contain_text("使用中")
    page.get_by_role("button", name="登録済みすべて").click()
    expect(page.get_by_role("button", name="選択した 3 件を確認")).to_be_enabled()
    page.locator(".ops-filters select").first.select_option("purpose:rerank")
    expect(page.locator(".ops-check-actions")).to_contain_text("非表示の 2件は実行しません")
    page.get_by_role("button", name="選択した 1 件を確認").click()
    expect(page.locator(".ops-progress")).to_be_visible()
    assert sent == [{"models": [{"connection": A, "model": "sample", "use": "rerank"}], "revision": "r1", "approved": True}]
    assert A in prompts[0] and B not in prompts[0]
    assert "契約によっては費用が発生する場合があります" in prompts[0]


def test_models_in_use_assigned_and_unconfirmed_are_told_apart(page, web_base_url):
    _open(page, web_base_url, [_target(A, "甲", "embed", in_use=True), _target(A, "甲", "rerank", assigned=True),
                               _target(B, "乙", "embed", in_use=None), _target(B, "乙", "rerank")])
    expect(page.get_by_role("button", name="使用中・指定済み（2件）")).to_be_visible()
    expect(page.get_by_role("button", name="選択した 2 件を確認")).to_be_enabled()
    expect(page.locator(".ops-group label small")).to_have_text(
        ["使用中", "指定済み", "使用状況は未確認", "登録のみ・未使用"])


def test_same_model_results_stay_with_their_connection(page, web_base_url):
    failed = _row(A, "ng", reason="時間切れ", stages=[
        {"label": "接続先の確認", "status": "ok", "detail": "確認できました。"},
        {"label": "推論の要求", "status": "ng", "detail": "時間内に返りませんでした。"}])
    runs = [_run("system", 1, [_row(A, "skipped")], state="completed", run_id="new", conditions={"source": "system"}),
            _run("system", 2, [failed, _row(B, "ok")], state="completed", run_id="old", conditions={"source": "system"})]
    _open(page, web_base_url, [_target(A, "甲", "embed"), _target(B, "乙", "embed")], runs)
    first, second = (page.locator(".ops-group").filter(has_text=addr) for addr in (A, B))
    expect(first.locator("summary").first).to_contain_text("要確認 1件")
    expect(first.locator("tbody")).to_contain_text("では未実施")
    first.locator(".ops-diagnostic summary").click()
    expect(first.locator(".ops-stages")).to_contain_text("時間内に返りませんでした。")
    second.locator("summary strong").click()
    expect(second.locator("tbody [data-outcome]")).to_have_text(["成功"])
    page.locator(".ops-filters select").nth(1).select_option("ng")
    expect(page.locator(".ops-group")).to_have_count(1)
    page.get_by_role("button", name="絞り込みを解除").click()
    expect(page.locator(".ops-group")).to_have_count(2)


def test_individual_check_updates_only_its_registered_model(page, web_base_url):
    def individual(run_id, row):
        return _run("model", 1, [row], state="completed", run_id=run_id, conditions={"source": "model"})

    def show(*runs):
        data["history"] = [*runs, bulk]
        page.reload()
        page.locator("#screen nav").get_by_role("button", name="モデル別").click()

    bulk = _run("system", 2, [_row(A, "ok"), _row(B, "ok")], state="completed", run_id="bulk",
                conditions={"source": "system"})
    data = _open(page, web_base_url, [_target(A, "甲", "embed"), _target(B, "乙", "embed")], [bulk])
    first, second = (page.locator(".ops-group").filter(has_text=addr) for addr in (A, B))
    expect(first.locator("tbody [data-outcome]")).to_have_text(["成功"])

    failed = individual("failed", _row(A, "ng", reason="時間切れ"))
    show(failed)
    expect(first.locator("summary").first).to_contain_text("要確認 1件")
    expect(second.locator("tbody [data-outcome]")).to_have_text(["成功"])

    draft = individual("draft", {**_row(A, "ok"), "target": None})
    other = individual("other", {"id": "api.postgres", "label": "DB", "status": "ng", "elapsed_ms": 5})
    show(draft, other, failed)
    expect(first.locator("summary").first).to_contain_text("要確認 1件")
    expect(page.locator("#screen nav").get_by_role("button", name="機能別")).to_have_text("機能別")

    show(individual("recovered", _row(A, "ok")), draft, other, failed)
    expect(first.locator("tbody [data-outcome]")).to_have_text(["成功"])
    expect(first.locator("summary").first).not_to_contain_text("要確認")


def test_disabled_target_is_not_selectable(page, web_base_url):
    _open(page, web_base_url, [_target(A, "甲", "embed", in_use=True, enabled=False)])
    expect(page.locator(".ops-group input")).to_be_disabled()
    expect(page.get_by_role("button", name="選択した項目を確認")).to_be_disabled()


def test_without_models_shows_where_to_register_and_keeps_other_checks(page, web_base_url):
    _open(page, web_base_url, [])
    expect(page.locator('#screen a[href="#connections"]')).to_be_visible()
    page.locator("#screen nav").get_by_role("button", name="総合").click()
    page.locator(".ops-group input").check()
    expect(page.get_by_role("button", name="選択した 1 件を確認")).to_be_enabled()


def test_changed_registration_reloads_the_list_and_keeps_the_reason(page, web_base_url):
    data = _open(page, web_base_url, [_target(A, "甲", "embed", in_use=True)])

    def refuse(route):
        data["models"] = {"revision": "r2", "targets": [_target(B, "乙", "embed", in_use=True)]}
        route.fulfill(status=409, json={"detail": "設定が変更されました。"})

    page.route("**/admin/ops/checks?background=true", refuse)
    page.on("dialog", lambda d: d.accept())
    page.get_by_role("button", name="選択した 1 件を確認").click()
    expect(page.locator(".ops-group")).to_contain_text(B)
    expect(page.locator(".ops-check-actions")).to_contain_text("設定が変更されました。")


def test_failure_order_and_history_scope(page, web_base_url):
    run = _run("system", 1, [{"id": "api.postgres", "label": "DB", "status": "ng", "elapsed_ms": 5}],
               state="completed", conditions={"source": "system"})
    _open(page, web_base_url, [], [run], tab="機能別")
    groups, past = page.locator(".ops-group > summary strong"), page.locator(".ops-history details")
    expect(groups).to_contain_text(["Neo4j", "PostgreSQL"])
    page.locator(".ops-filters select").nth(2).select_option("failure")
    expect(groups.first).to_contain_text("PostgreSQL")
    expect(past).to_have_count(1)
    page.locator("#screen nav").get_by_role("button", name="総合").click()
    only = page.get_by_role("checkbox", name="表示中の項目だけ")
    expect(only).not_to_be_checked()
    expect(past).to_have_count(1)
    only.check()
    expect(past).to_have_count(0)
    only.uncheck()
    expect(past).to_have_count(1)


def test_individual_model_check_is_in_history_without_changing_filters(page, web_base_url):
    row = {"id": "codex.codex", "label": "回答の確認", "status": "ok", "elapsed_ms": 5}
    run = _run("model", 1, [row], state="completed", connection="試験用", model="sample-model",
               conditions={"source": "model"})
    _open(page, web_base_url, [], [run], tab="機能別")
    past = page.locator(".ops-history details").filter(has_text="試験用　sample-model")
    past.locator("summary").first.click()
    expect(past).to_contain_text("モデルの個別確認")
    expect(past).to_contain_text("codex.codex")


@pytest.mark.slow
def test_method_settings_show_only_the_check_summary(page, web_base_url):
    _install_console(page)
    row = {"id": "codex.codex", "label": "回答の確認", "status": "ok", "elapsed_ms": 5}
    job = _run("model", 2, [row], model="sample-model", connection="試験用", current="道具の確認")
    page.route("**/admin/ops/background", lambda r: r.fulfill(json={"model": job}))
    page.goto(f"{web_base_url}/admin.html#model-settings")
    panel = page.locator(".ops-progress")
    expect(panel).to_contain_text("処理中　道具の確認")
    expect(panel).to_contain_text("1 / 2 件")
    expect(panel.get_by_role("button", name="中止する")).to_be_visible()
    expect(panel.locator("table")).to_have_count(0)
    job.update(state="completed", current=None, results=[
        row, {"id": "codex.sample_tools", "label": "道具の確認", "status": "ng", "elapsed_ms": 10, "reason": "応答なし"}])
    expect(panel.locator(".adm-row[role=status]")).to_contain_text("失敗 1件 ・ 成功 1件")
    expect(panel.get_by_role("button", name="結果を閉じる")).to_be_visible()
    expect(panel.locator("table")).to_have_count(0)
    page.locator('#sections a[href="#profiles"]').click()
    expect(panel.locator("table")).to_contain_text("応答なし")
