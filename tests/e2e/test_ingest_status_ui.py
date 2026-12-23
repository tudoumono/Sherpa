from __future__ import annotations

import json

from mock_api import WORLD_STATUS_RESP, install_api_mocks
from playwright.sync_api import expect
from _ingest_ui import RUNNING_PROGRESS, BUSY_ACTIONS, ACCEPTED, _fulfill, _route_json, _open, _pick_project_a


def test_status_shows_counts_as_of_and_recount_button(page, web_base_url):
    """完了時点の件数に集計時刻を表示し、「件数を数え直す」で更新する。"""
    _open(page, web_base_url, status={"counts_as_of": None, "last_completed_counts": None})
    stat = page.locator('[data-stat="w1"]')
    expect(stat).to_contain_text("件数はまだ数えていません")

    recount_calls = []

    def handle_recount(route):
        recount_calls.append(route.request.method)
        _fulfill(route, {**WORLD_STATUS_RESP, "ok": True, "world_id": "w1",
                         "counts_as_of": "2026-09-01T03:12:00+00:00"})

    page.route("**/worlds/w1/recount", handle_recount)
    _route_json(page, "**/worlds/w1/status", {**WORLD_STATUS_RESP, "counts_as_of": "2026-09-01T03:12:00+00:00",
                                              "last_completed_counts": None, "last_completed_at": None})

    stat.locator('details.adv summary').click()
    stat.locator('[data-recount="w1"]').click()
    expect(stat.locator("details.adv[open]")).to_contain_text("時点")
    expect(stat).not_to_contain_text("件数はまだ数えていません")
    assert recount_calls == ["POST"]


def test_status_detail_shows_failed_files_and_reconvert_button_calls_endpoint(page, web_base_url):
    """「詳細を表示」の折りたたみに失敗ファイル一覧（平文の理由＋対処）と各段の要約を出し、各行の「再変換」ボタンは
    確認ダイアログの上で `POST /worlds/{id}/reconvert` を `{rel}` 付きで呼ぶ。"""
    _open(page, web_base_url, status={
        "office_failed": 1,
        "failed_files": {
            "items": [{"doc": "旧料金表.xls", "stage": "legacy_conversion", "reason": "legacy_conversion_timeout"}],
            "total": 1, "truncated": False,
        },
        "stage_summary": {
            "office_md": {"converted": 2, "failed": 1, "unsupported": 0},
            "es": {"available": True, "error": None, "chunks": 6},
            "neo4j": {"nodes": 4, "edges": 3, "duration_sec": 0.5},
        },
        "failure_reason_catalog": {
            "legacy_conversion_timeout": {"label": "タイムアウト", "advice": "時間をおいて再試行してください。"},
        },
    })
    reconvert_bodies = []

    def handle_reconvert(route):
        reconvert_bodies.append(json.loads(route.request.post_data or "{}"))
        _fulfill(route, {"ok": True, "world_id": "w1", "run_id": 7, "joined": False,
                         "note": "受け付けました。このファイルだけを変換し直しています。"}, status=202)

    page.route("**/worlds/w1/reconvert", handle_reconvert)

    stat = page.locator('[data-stat="w1"]')
    details = stat.locator("details.adv")
    expect(details).to_be_visible()
    details.locator("summary").click()
    expect(details).to_contain_text("旧料金表.xls")
    expect(details).to_contain_text("タイムアウト")
    expect(details).to_contain_text("時間をおいて再試行してください")
    expect(details).to_contain_text("資料の読み取り")

    btn = details.locator('[data-reconvert-wid="w1"][data-rel="旧料金表.xls"]')
    expect(btn).to_have_count(1)
    page.once("dialog", lambda d: d.accept())
    btn.click()

    expect(page.locator("#listmsg")).not_to_contain_text("再変換できません")   # 受け付けられ、エラーにならない
    assert reconvert_bodies == [{"rel": "旧料金表.xls"}]


def test_pickbtn_disabled_while_ingest_running(page, web_base_url):
    """登録ボタン（`pickbtn`）は、実行中の資料フォルダが1件でもあれば無効化し平文の理由（`title`）を添える
    （登録処理全体は長時間かつ排他のため、実行中に別の登録を投げると固まって見える）。実行中でなくなれば再び有効化される。
    登録済みのため `regcard` 自体は非表示だが、`disabled`/`title` は表示状態と独立に検証できる。"""
    _open(page, web_base_url, status={"running_progress": RUNNING_PROGRESS, "ingest_active": True,
                                      "actions": BUSY_ACTIONS})

    pickbtn = page.locator("#pickbtn")
    expect(pickbtn).to_be_disabled()
    expect(pickbtn).to_have_attribute("title", "取り込みの実行中は登録できません")
    steps = page.locator(".ingest-steps")   # 取り込み系の段では 済✓/現在(件数付き)/残り が1行に並ぶ
    expect(steps).to_be_visible()
    expect(steps.locator(".step.done")).to_have_count(3)          # scanning/office_md/graph_build が済
    expect(steps.locator(".step.now")).to_contain_text("検索できるように登録")
    expect(page.locator(".active-run .ui-progress-count")).to_have_text("42 / 100 件")
    expect(page.locator(".active-run progress")).to_have_attribute("value", "42")
    expect(page.locator(".active-run")).to_contain_text("この工程の残り 58 件")
    expect(steps.locator(".step.todo")).to_have_count(1)          # finalize が残り

    _route_json(page, "**/worlds/w1/status", WORLD_STATUS_RESP)
    page.reload()
    expect(pickbtn).to_be_enabled()


def test_status_separates_completed_available_and_running_and_uses_api_action_locks(page, web_base_url):
    _open(page, web_base_url, status={
        "indexed": 0, "scanned": 2, "es_chunks": 0,
        "running_progress": RUNNING_PROGRESS, "ingest_active": True, "actions": BUSY_ACTIONS,
    })
    stat = page.locator('[data-stat="w1"]')
    expect(stat).to_contain_text("最後に成功した取り込み")
    expect(stat).to_contain_text("現在使える状態")
    expect(stat).to_contain_text("進行中の取り込み")
    expect(stat).to_contain_text("文字として読める資料の本文を直接探すことはできます")
    expect(stat).to_contain_text("仕上げが終わるまで")
    reason = "取り込み中のため、この操作はできません。終わってからお試しください"
    expect(page.locator('.action-lock-note')).to_have_text(reason)
    for selector in ('[data-recount="w1"]', '[data-refresh="w1"]', '[data-del="w1"]'):
        expect(page.locator(selector)).to_be_disabled()


def test_top_notice_collects_previous_failure_and_failed_documents(page, web_base_url):
    _open(page, web_base_url, status={
        "last_run_status": "failed",
        "last_failure_message": "前回の取り込みは失敗しました（資料どうしの関係を書き込めませんでした）",
        "failed_files": {"items": [], "total": 3, "truncated": False},
    })
    notice = page.locator("#workerbanner")
    expect(notice).to_be_visible()
    expect(notice).to_contain_text("資料どうしの関係を書き込めませんでした")
    expect(notice).to_contain_text("読み取れなかった資料が 3 件")


def test_pickbtn_recovers_after_transient_status_failure_during_polling(page, web_base_url):
    """`loadStat` の自己ポーリング中に 404 以外の一時的な失敗（ネットワーク瞬断・5xx等）が起きても、既知の実行中
    資料フォルダのポーリングは止まらない（止まると `pickbtn` が「実行中」表示のまま永久に無効化される回帰）。"""
    install_api_mocks(page)
    state = {"calls": 0}

    def handle_status(route):
        state["calls"] += 1
        if state["calls"] == 1:
            _fulfill(route, {**WORLD_STATUS_RESP, "running_progress": RUNNING_PROGRESS,
                             "ingest_active": True, "actions": BUSY_ACTIONS})
        elif state["calls"] == 2:
            _fulfill(route, {"detail": "boom"}, status=500)
        else:
            _fulfill(route, WORLD_STATUS_RESP)

    page.route("**/worlds/w1/status", handle_status)
    page.goto(f"{web_base_url}/ingest.html")
    page.clock.install()

    pickbtn = page.locator("#pickbtn")
    expect(pickbtn).to_be_disabled()

    page.clock.fast_forward(3500)   # 2回目のポーリング＝一時的な500失敗（ポーリングは継続する）
    expect(page.locator('[data-stat="w1"]')).to_contain_text("状況を取得できません: boom")
    expect(pickbtn).to_be_disabled()

    page.clock.fast_forward(3500)   # 3回目のポーリング＝復旧して running_progress が無くなる
    expect(pickbtn).to_be_enabled()


def test_failed_list_retry_reconverts_one_file_and_never_rebuilds_the_whole_folder(page, web_base_url):
    """失敗の一覧の「やり直す」は、その 1 件だけの読み取り直し（POST /worlds/{id}/reconvert）を呼ぶ。
    資料フォルダ全体の作り直し（POST /ingest/rerun）は呼ばず、表の行にも「やり直す」を出さない。"""
    requests = []
    page.on("request", lambda r: requests.append((r.method, r.url.split("?")[0].split("/", 3)[3])))
    _open(page, web_base_url, status={
        "office_failed": 1,
        "failed_files": {"items": [{"doc": "旧料金表.xls", "stage": "legacy_conversion", "reason": "legacy_conversion_timeout"}],
                         "total": 1, "truncated": False},
        "failure_reason_catalog": {"legacy_conversion_timeout": {"label": "タイムアウト", "advice": ""}},
    })
    _route_json(page, "**/worlds/w1/reconvert", {"ok": True, "world_id": "w1", "run_id": 7, "joined": False,
                                                 "note": ACCEPTED}, status=202)

    page.click('[data-state="failed"]')
    expect(page.locator("#rows tr", has_text="BILLGEN.cbl")).to_be_visible()
    expect(page.locator("#rows button", has_text="やり直す")).to_have_count(0)

    stat = page.locator('[data-stat="w1"]')
    stat.locator("details.adv summary").click()
    btn = stat.locator('[data-reconvert-wid="w1"][data-rel="旧料金表.xls"]')
    expect(btn).to_have_text("やり直す")
    page.once("dialog", lambda d: d.accept())
    btn.click()

    page.wait_for_load_state("networkidle")
    assert ("POST", "worlds/w1/reconvert") in requests
    assert not [r for r in requests if r[1] == "ingest/rerun"]


def test_folder_and_disk_failure_do_not_mean_empty_or_ready(page, web_base_url):
    records = install_api_mocks(page)
    page.route("**/worlds", lambda r: _fulfill(r, {"worlds": []}) if r.request.method == "GET" else r.fallback())
    page.goto(f"{web_base_url}/ingest.html")
    page.route("**/fs/list?*", lambda r: _fulfill(r, {"path": "", "entries": [], "incomplete": True}), times=1)
    page.locator("#pickbtn").click()
    expect(page.locator("#pbody")).to_contain_text("一部のフォルダ")
    expect(page.locator("#pbody")).not_to_contain_text("ありません")
    page.locator("#pcancel").click()
    _pick_project_a(page)
    page.route("**/worlds/disk-estimate", lambda r: r.abort(), times=1)
    page.locator("#regbtn").click()
    expect(page.locator("#regdisk")).to_contain_text("必要な空き容量を確認できません")
    page.locator("#regdisk").get_by_text("やめる").click()
    assert not records["world_register"]
    expect(page.locator("#regbtn")).to_be_enabled()


def test_current_step_count_is_not_the_whole_stage(page, web_base_url):
    progress = {**RUNNING_PROGRESS, "stage": "graph_build", "stage_label": "グラフ作成",
                "step_label": "ソースを解析中", "step_done": 99, "step_total": 100}
    _open(page, web_base_url, status={"running_progress": progress, "ingest_active": True,
                                      "actions": BUSY_ACTIONS})
    current = page.locator(".active-run .ui-progress")
    expect(current).to_contain_text("ソースを解析中")
    expect(current).to_contain_text("今の作業の残り 1 件")
    expect(current).not_to_contain_text("この工程の残り")


def test_elapsed_time_belongs_to_step_without_total(page, web_base_url):
    progress = {**RUNNING_PROGRESS, "step_label": "件数を集計中", "step_total": None,
                "step_started_at": "2026-01-01T00:00:00Z"}
    _open(page, web_base_url, status={"running_progress": progress, "ingest_active": True,
                                      "actions": BUSY_ACTIONS})
    expect(page.locator(".active-run .ui-progress")).to_contain_text("今の作業の経過")


def test_fill_requires_confirmation_and_only_requests_missing_vectors(page, web_base_url):
    _open(page, web_base_url)
    calls = []

    def capture(route):
        calls.append(route.request.url.split("?")[-1])
        _fulfill(route, {"note": ACCEPTED}, status=202)

    page.route("**/worlds/w1/refresh**", capture)
    page.locator(".folder-embedding summary").click()
    fill = page.locator('[data-choice="fill"]')
    page.once("dialog", lambda dialog: dialog.dismiss())
    fill.click()
    assert not calls
    page.once("dialog", lambda dialog: dialog.accept())
    fill.click()
    expect(page.locator("#listmsg")).to_contain_text(ACCEPTED)
    assert calls == ["embedding=fill&confirm_cost=true"]
