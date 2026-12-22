from __future__ import annotations

import json
import re

import pytest
from mock_api import PREVIEW, PREVIEW_GRAPH, USER_MEMBER, WORLD, WORLD_STATUS_RESP, install_api_mocks
from playwright.sync_api import expect

RUNNING_PROGRESS = {"stage": "es_index", "stage_label": "検索できるように登録中",
                    "done": 42, "total": 100, "updated_at": "2026-09-04T00:00:00+00:00"}
BUSY_ACTIONS = {name: {"allowed": False, "reason": "取り込み中のため、この操作はできません。終わってからお試しください"}
                for name in ("recount", "refresh", "rag_regenerate_rules", "delete", "reconvert")}
ACCEPTED = "受け付けました。状況は取り込み状況でご確認ください。"
_PREVIEW_URL = re.compile(r"/ingest/preview(\?|$)")   # 一覧の応答。`/ingest/preview/graph`（関係を確認）は含めない
SCAN_PDF = "4期/02_設計/01_基本設計/スキャン図面.pdf"
BASIC_DESIGN = "4期/02_設計/01_基本設計"
SOURCE_DIR = "4期/03_開発/01_ソース"


def _fulfill(route, body, status=200):
    route.fulfill(status=status, content_type="application/json", body=json.dumps(body))


def _route_json(page, pattern, body, status=200):
    page.route(pattern, lambda route: _fulfill(route, body, status))


def _open(page, web_base_url, status=None, preview=None, graph=None, **mock_kw):
    """ingest.html を開く。status／preview／graph を渡すと /worlds/w1/status・/ingest/preview・/ingest/preview/graph の応答を差し替える。"""
    records = install_api_mocks(page, **mock_kw)
    if status is not None:
        _route_json(page, "**/worlds/w1/status", {**WORLD_STATUS_RESP, **status})
    if preview is not None:
        _route_json(page, _PREVIEW_URL, preview)
    if graph is not None:
        _route_json(page, "**/ingest/preview/graph**", graph)
    page.goto(f"{web_base_url}/ingest.html")
    return records


def _doc(name, **kw):
    return {"name": name, "path": name, "doctype": None, "branch": None, "analyzer": None,
            "state": "ready", "label": "使えます", "reason": None,
            "folder": "", "top_scope": "", "phase": "", "category": "", **kw}


def _open_tab(page, name):
    page.locator(f"#tabbtn-{name}").click()
    expect(page.locator(f"#tab-{name}")).to_be_visible()


def _open_folder(page, path):
    """一覧で最上位から `path` までのフォルダを順に開く（一覧は選んだフォルダの直下だけを出す）。"""
    page.locator('#tree [data-folder=""]').click()
    parts = path.split("/")
    for i in range(1, len(parts) + 1):
        page.locator(f'#rows button[data-open-folder="{"/".join(parts[:i])}"]').click()


def _pick_project_a(page):
    page.locator("#pickbtn").click()
    page.locator("#pbody [data-cd='/mnt/c']").click()
    page.locator("#pbody [data-cd='/mnt/c/ProjectA']").click()
    page.locator("#pchoose").click()


@pytest.mark.parametrize("status,texts", [
    ({"last_run_status": "failed",
      "last_run_warnings": ["office_md:derived_publish_failed:OSError",
                            "office_md_blocked:a:b.xlsx\tunhandled_exception:RuntimeError"]},
     # `:` を含むファイル名でも途切れない（doc と reason はタブ区切り）
     ["前回の取り込みは失敗しました", "Office 資料を読み取れませんでした", "a:b.xlsx"]),
    ({"analyzer_declined_as_document": 2, "analyzer_declined": 3},
     ["担当なし（資料扱い）2 件", "未対応 3 件"]),
    ({"unreachable_as_text": 5, "unreachable_by_reason": {"encoding_undetermined": 2, "binary": 1},
      "encoding_partial_count": 4},
     ["本文が読めず対象外 5 件", "文字コード判別不能 2", "バイナリ 1", "一部が化けている（要確認） 4 件"]),
    ({"last_run_status": "failed", "last_run_warnings": ["unreadable_code_file"],
      "last_run_blocked": [{"doc": "PROG.cbl", "reason": "unreadable_code_file"}]},
     ["前回の取り込みは失敗しました", "PROG.cbl", "取り込みを停止しました"]),
    ({"ingest_notices": [{"code": "walk_unreadable_dir", "count": 2}, {"code": "graph_source_oversize", "count": 1}]},
     ["2 件のフォルダを開けず", "1 件のソース資料は大きすぎるため、資料どうしの関係に含めていません"]),
], ids=["failed_and_generic_office_md", "analyzer_declined", "unreachable_breakdown", "unreadable_code_blocked",
        "silent_drops_noticed"])
def test_status_summary_shows_run_failures_and_breakdowns(page, web_base_url, status, texts):
    """状況欄: 前回の失敗・汎用 office_md warning・アナライザ不採用の内訳・読めず対象外の理由別内訳・
    不可読コードによる停止（対象ファイル名付き）を平文で出す。"""
    _open(page, web_base_url, status=status)
    stat = page.locator('#main-content')
    for text in texts:
        expect(stat).to_contain_text(text)


@pytest.mark.parametrize("doc,texts", [
    (_doc("PROG.cbl", state="unreadable", label="読み取れません", reason="read_failed"),
     ["読み取り不可"]),
    (_doc("PROG.cbl", doctype="cobol", branch="source", analyzer="cobol",
          state="unknown", label="状態を確認できませんでした"),
     ["状態を確認できませんでした"]),
    (_doc("PROG.cbl", doctype="cobol", branch="source", analyzer="cobol",
          state="unreadable", label="読み取れません", reason="unreadable_code_file"),
     ["読み取り不可", "コードを読み取れなかったため取り込みを止めました"]),
], ids=["unreadable", "unknown", "unreadable_code_file"])
def test_document_list_shows_unreadable_and_unknown_as_distinct_from_ready(page, web_base_url, doc, texts):
    """`state=unreadable`／`unknown` は `STATE.ready` へ倒れず（黙って「使えます」にしない）専用の表示になり、
    「⚠ 失敗」フィルタでも消えない。表の行に「やり直す」は出さず、読み取り不可の行は元のファイルを直してからの「今すぐ更新」を案内する。"""
    _open(page, web_base_url, preview={**PREVIEW, "documents": [doc]})

    row = page.locator("#rows tr", has_text="PROG.cbl")
    for text in texts:
        expect(row).to_contain_text(text)
    expect(row).not_to_contain_text("使えます")
    expect(row).not_to_contain_text("unreadable_code_file")

    page.click('[data-state="failed"]')
    expect(row).to_be_visible()
    expect(row.locator("[data-rerun]")).to_have_count(0)
    if doc["state"] == "unreadable":
        expect(row).to_contain_text("元のファイルを直してから「今すぐ更新」を押してください")


def test_scanned_pdf_with_unread_pages_shows_warning_badge(page, web_base_url):
    """画像で読んだ PDF のうち読めていないページがある文書にだけ、未読の注意バッジを出す。"""
    doc = _doc(SCAN_PDF, provenance={"method": "vision", "pdf_pages": {"total": 25, "over_limit": 5, "unread": 1}})
    _open(page, web_base_url, preview={**PREVIEW, "documents": [doc]})
    expect(page.locator("#rows tr", has_text="スキャン図面.pdf")).to_contain_text("全 25 ページのうち一部は未読")


def test_ingest_new_redirects_to_merged_page(page, web_base_url):
    """旧「資料を取り込む」(ingest-new.html) は統合画面 ingest.html へリダイレクトする。"""
    install_api_mocks(page)
    page.goto(f"{web_base_url}/ingest-new.html")
    page.wait_for_url("**/ingest.html")
    expect(page.locator("#list")).to_contain_text("4期更改")
    _open_folder(page, BASIC_DESIGN)
    expect(page.locator("#rows")).to_contain_text("税計算仕様書.md")


def test_folder_picker_diff_and_register_flow(page, web_base_url):
    records = install_api_mocks(page)
    state = {"registered": False}   # 登録フォームは未登録のときだけ出る＝未登録状態から始める

    def handle_worlds(route):
        if route.request.method == "POST":
            state["registered"] = True
            _fulfill(route, {"ok": True, "world_id": "w1", "run_id": 501, "joined": False, "note": ACCEPTED})
            records["world_register"].append(route.request.post_data_json)
            return
        _fulfill(route, {"worlds": [WORLD] if state["registered"] else []})

    page.route("**/worlds", handle_worlds)
    page.goto(f"{web_base_url}/ingest.html")

    expect(page.locator("#regcard")).to_be_visible()
    expect(page.locator("#currentcard")).to_be_hidden()

    page.locator("#pickbtn").click()
    expect(page.locator("#ovl")).to_have_class(re.compile(r"\bopen\b"))
    page.locator("#pbody [data-cd='/mnt/c']").click()
    page.locator("#pbody [data-cd='/mnt/c/ProjectA']").click()
    page.locator("#pchoose").click()

    expect(page.locator("#chosen")).to_contain_text("/mnt/c/ProjectA")
    expect(page.locator("#label")).to_have_value("ProjectA")
    expect(page.locator("#diffbtn")).to_be_enabled()
    expect(page.locator("#regbtn")).to_be_enabled()

    page.locator("#diffbtn").click()
    expect(page.locator("#diffout")).to_contain_text("追加 2")
    expect(page.locator("#diffout")).to_contain_text("TAXCALC.cbl")

    page.locator("#regbtn").click()
    expect(page.locator("#regmsg")).to_contain_text("受け付けました")
    # 登録が済んだら登録フォームは消え、登録中のフォルダと操作だけが残る（更新の入口は1つ）
    expect(page.locator("#regcard")).to_be_hidden()
    expect(page.locator("#currentcard")).to_be_visible()
    expect(page.locator("#list")).to_contain_text("4期更改")
    expect(page.locator('[data-refresh="w1"]')).to_be_visible()

    assert records["world_diff"][-1]["path"] == "/mnt/c/ProjectA"
    assert records["world_register"][-1]["path"] == "/mnt/c/ProjectA"
    assert records["world_register"][-1]["label"] == "ProjectA"


def test_register_success_resyncs_status_section(page, web_base_url):
    """資料フォルダを登録すると、下段（取り込み状況）が自動で再同期され、登録した資料フォルダの文書が表示される。
    単一の資料フォルダ契約では選択の余地が無いため、下段セレクタは常に非表示。"""
    install_api_mocks(page)
    new_world = {"world_id": "w2", "label": "ProjectA", "root_path": "/mnt/c/ProjectA",
                 "storage_mode": "external_reference"}
    new_preview = {**PREVIEW, "documents": [
        {"name": "新フォルダ文書.md", "doctype": "md", "state": "ready", "branch": "office", "analyzer": None,
         "folder": "", "top_scope": "ProjectA"},
    ]}
    state = {"registered": False}

    def handle_worlds(route):
        if route.request.method == "POST":
            state["registered"] = True
            _fulfill(route, {"ok": True, "world_id": new_world["world_id"], "run_id": 502, "joined": False,
                             "note": ACCEPTED})
            return
        _fulfill(route, {"worlds": [new_world] if state["registered"] else []})

    def handle_preview(route):
        _fulfill(route, new_preview if (state["registered"] and "world=w2" in route.request.url) else PREVIEW)

    page.route("**/worlds", handle_worlds)
    page.route(_PREVIEW_URL, handle_preview)
    _route_json(page, "**/worlds/*/status",
                {"ok": True, "indexed": 1, "office_md": 1, "skipped_office": 0, "office_failed": 0,
                 "skipped_other": 0, "graph_nodes": 0, "es_chunks": 1})

    page.goto(f"{web_base_url}/ingest.html")
    expect(page.locator("#regcard")).to_be_visible()
    expect(page.locator("#tabarea")).to_be_hidden()   # 未登録のあいだはタブごと出さない

    _pick_project_a(page)
    page.locator("#regbtn").click()

    expect(page.locator("#regmsg")).to_contain_text("受け付けました")
    expect(page.locator("#rows")).to_contain_text("新フォルダ文書.md")
    expect(page.locator("#version")).to_have_value("w2")
    expect(page.locator("#tabarea")).to_be_visible()
    expect(page.locator("#version")).to_be_hidden()   # 1件でも選択UIは出さない


def test_register_shows_optimistic_row_before_world_appears(page, web_base_url):
    """登録受付直後、`GET /worlds` にまだ現れていなくても、受付応答の `world_id` で「取り込み中…」の
    楽観的なプレースホルダ行を即時表示する。"""
    install_api_mocks(page)

    def handle_worlds(route):
        if route.request.method == "POST":
            _fulfill(route, {"ok": True, "world_id": "w9", "run_id": 901, "joined": False, "note": ACCEPTED})
            return
        _fulfill(route, {"worlds": []})   # 世界行の作成自体が背景処理のため受付直後はまだ現れない

    page.route("**/worlds", handle_worlds)
    _route_json(page, "**/ingest/runs**", {"world": "w9", "runs": []})

    page.goto(f"{web_base_url}/ingest.html")
    page.clock.install()      # 追跡ループの再ポーリングを進めない＝この状態で固定して観察

    _pick_project_a(page)
    page.locator("#regbtn").click()

    expect(page.locator("#regcard")).to_be_hidden()
    expect(page.locator("#currentcard")).to_be_visible()
    expect(page.locator("#list")).to_contain_text("ProjectA")
    expect(page.locator("#list")).to_contain_text("取り込み中")


def test_delete_returns_screen_to_unregistered_state(page, web_base_url):
    """登録中の資料フォルダを削除すると未登録状態へ戻り、別のフォルダを登録できる画面が再び出る。
    削除も即受付・派生物の削除は背景実行。受付直後は行に「検索用データを削除しています」の進捗が出て、
    行のポーリング（3秒間隔・`page.clock` で早送り）が完了（status が 404）を検知すると一覧が未登録状態へ戻る。"""
    install_api_mocks(page)
    state = {"accepted": False, "done": False}
    counts = {"ok": True, "world_id": "w1", "indexed": 1, "office_md": 0, "skipped_office": 0,
              "office_failed": 0, "skipped_other": 0, "graph_nodes": 0, "es_chunks": 1}

    def handle_delete(route):
        state["accepted"] = True
        _fulfill(route, {"ok": True, "world_id": "w1", "run_id": 601, "joined": False,
                         "note": "受け付けました。削除が完了すると一覧から消えます。"})

    def handle_status(route):
        if not state["accepted"]:
            _fulfill(route, {**counts, "running_progress": None, "ingest_active": False,
                             "actions": WORLD_STATUS_RESP["actions"]})
        elif not state["done"]:
            state["done"] = True   # 次回ポーリングから完了（404）を返す
            _fulfill(route, {**counts, "running_progress": {
                "stage": "deleting", "stage_label": "検索用データを削除中",
                "done": None, "total": None, "updated_at": "2026-09-01T00:00:00+00:00"},
                "ingest_active": True, "actions": BUSY_ACTIONS})
        else:
            _fulfill(route, {"detail": "資料フォルダが見つかりません"}, status=404)

    page.route("**/worlds", lambda route: _fulfill(route, {"worlds": [] if state["done"] else [WORLD]}))
    page.route("**/worlds/w1", handle_delete)
    page.route("**/worlds/w1/status", handle_status)

    page.goto(f"{web_base_url}/ingest.html")
    page.clock.install()
    expect(page.locator("#currentcard")).to_be_visible()
    expect(page.locator("#list")).to_contain_text("4期更改")
    expect(page.locator("#regcard")).to_be_hidden()

    _open_tab(page, "rules")
    page.locator('[data-set="README.md"]').select_option("exclude")
    expect(page.locator("#rules-dot")).to_be_visible()

    page.once("dialog", lambda d: d.accept())
    page.locator('[data-del="w1"]').click()
    expect(page.locator('[data-stat="w1"]')).to_contain_text("検索用データを削除中")

    page.clock.fast_forward(3500)
    expect(page.locator("#regcard")).to_be_visible()
    expect(page.locator("#currentcard")).to_be_hidden()
    expect(page.locator("#list")).not_to_contain_text("4期更改")
    expect(page.locator("#tabarea")).to_be_hidden()
    assert page.evaluate("window.RulesTab.isDirty()") is False   # 消えた資料フォルダの下書きを次の登録へ持ち越さない


def test_ingest_status_page_shows_loading_then_rows(page, web_base_url):
    """一覧・ツリーに読み込み中表示が出て、データ到着後に一覧へ切り替わる（応答を保留して決定的に観測）。"""
    install_api_mocks(page)
    pending: dict = {}
    page.route(_PREVIEW_URL, lambda route: pending.update(route=route))
    page.goto(f"{web_base_url}/ingest.html")

    expect(page.locator("#rows")).to_contain_text("読み込み中")
    expect(page.locator("#tree")).to_contain_text("読み込み中")

    _fulfill(pending["route"], PREVIEW)
    expect(page.locator("#rows")).not_to_contain_text("読み込み中")
    _open_folder(page, BASIC_DESIGN)
    expect(page.locator("#rows")).to_contain_text("税計算仕様書.md")


@pytest.mark.parametrize("registered", [False, True], ids=["no_world", "preview_failure"])
def test_preview_unavailable_shows_plain_state_not_stuck_spinner(page, web_base_url, registered):
    """範囲ツリー・一覧のスピナーが回り続けない（回帰）。資料フォルダが1件も無いときは `/ingest/preview`
    （world 未指定を 422 で拒否）自体を呼ばず平文の空状態へ、`/ingest/preview` が失敗（503等）しても平文のエラー表示へ倒れる。"""
    install_api_mocks(page)
    preview_calls = []

    def handle_preview(route):
        preview_calls.append(route.request.url)
        if registered:
            _fulfill(route, {"detail": "グラフを読み込めません。しばらくしてからお試しください"}, 503)
        else:
            _fulfill(route, {"detail": [{"type": "string_pattern_mismatch", "loc": ["query", "world"]}]}, 422)

    if not registered:
        _route_json(page, "**/worlds", {"worlds": []})
    page.route(_PREVIEW_URL, handle_preview)
    page.goto(f"{web_base_url}/ingest.html")

    text = "取り込み状況を取得できません" if registered else "まだ資料フォルダが登録されていません"
    for pane in ("#tree", "#rows"):
        expect(page.locator(pane)).to_contain_text(text)
        expect(page.locator(f"{pane} .spinner")).to_have_count(0)
    assert bool(preview_calls) == registered   # 資料フォルダ 0 件は preview 自体を呼ばない


def test_ingest_documents_show_provenance_badges(page, web_base_url):
    """各文書に「どう読み取ったか」の平文バッジが出る。コード文書（branch=source）の行とプレビューの各項目には
    担当アナライザ「解析: <表示名>」を出し、資料（analyzer=None）には出さない。全文検索のヒットカードにも由来を出す。"""
    _open(page, web_base_url)
    _open_folder(page, BASIC_DESIGN)

    rows = page.locator("#rows")
    expect(rows).to_contain_text("旧料金表.xls")
    expect(rows).to_contain_text("Office から直接読み取り")
    expect(rows).to_contain_text("旧形式を変換してから読み取り（LibreOffice）")
    expect(rows).to_contain_text("AI が画像を見て読み取り（数値は要確認）")
    expect(rows).to_contain_text("照合で差分あり")
    tip = rows.locator(".provbadge.warn").first
    expect(tip).to_have_attribute("title", "別の方法で読むと追加の内容が見つかりました。原本を確認してください")
    doc_row = rows.locator("tr", has_text="税計算仕様書.md")
    expect(doc_row).to_be_visible()
    expect(doc_row).not_to_contain_text("解析:")

    _open_folder(page, SOURCE_DIR)
    cobol_row = rows.locator("tr", has_text="TAXCALC.cbl")
    expect(cobol_row).to_contain_text("解析: COBOL")   # 内部名（cobol）でなく表示ラベル
    expect(cobol_row).not_to_contain_text("解析: cobol")

    page.locator("#esq").fill("料金")
    page.locator("#esbtn").click()
    hits = page.locator("#eshits")
    expect(hits).to_contain_text("スキャン図面.pdf")
    expect(hits).to_contain_text("AI が画像から読み取り")
    expect(hits).to_contain_text("照合で差分あり")

    page.click("#detailbtn")
    ents = page.locator("#pv-ents")
    expect(ents.locator(".ent", has_text="TAX-RATE")).to_contain_text("解析: COBOL")
    expect(ents.locator(".ent", has_text="税計算仕様書.md")).not_to_contain_text("解析:")


def test_ingest_legacy_ocr_method_shows_backward_compat_badge(page, web_base_url):
    """tesseract 撤去前に作られた派生 md の来歴（method="ocr"／extraction_method="ocr"）は、バッジ／ヒットカードで
    無表示にならず「旧方式」だとわかる平文で表示する（表示のみの後方互換）。
    「解析:」表示は `analyzer`（Analyzer.name）を使い `doctype` とは独立（回帰）で、未知の名前は大文字化しない。"""
    dummy = _doc("thing.dummy", doctype="ダミー言語", branch="source", analyzer="dummylang")
    legacy_preview = {**PREVIEW, "documents": [dummy] + [
        ({**d, "provenance": {"method": "ocr", "confidence": 0.4}} if d["name"] == SCAN_PDF else d)
        for d in PREVIEW["documents"]
    ]}
    _open(page, web_base_url, preview=legacy_preview)
    _route_json(page, "**/admin/es/search**", {
        "world": "w1", "query": "料金", "scope_paths": [], "hits": [
            {"doc_id": SCAN_PDF, "line": 3, "snippet": "旧方式で読み取った本文。", "score": 2.1,
             "ext": ".pdf", "extraction_method": "ocr", "confidence": 0.4}]})
    page.reload()

    row = page.locator("#rows tr", has_text="thing.dummy")   # フォルダの外の資料は最上位に出る
    expect(row).to_contain_text("解析: dummylang")
    expect(row).not_to_contain_text("解析: ダミー言語")

    _open_folder(page, BASIC_DESIGN)
    expect(page.locator("#rows")).to_contain_text("スキャン図面.pdf")
    expect(page.locator("#rows")).to_contain_text("画像から文字を読み取り（旧方式）")

    page.locator("#esq").fill("料金")
    page.locator("#esbtn").click()
    hits = page.locator("#eshits")
    expect(hits).to_contain_text("スキャン図面.pdf")
    expect(hits).to_contain_text("画像から読み取り（旧）")


def test_page_and_detail_button_admin_only(page, web_base_url):
    """資料フォルダ登録/更新/削除・取り込み状況・全文検索は admin 限定 API のため、画面全体を非 admin には
    access-denied だけ見せる（nav の「資料」タブも admin のみ）。「詳細（管理）」も admin のみ。
    /auth/me 失敗時は fail-safe で非表示・access-denied 側。"""
    install_api_mocks(page)                       # 既定=admin
    page.goto(f"{web_base_url}/ingest.html")
    expect(page.locator("#main-content")).to_be_visible()
    expect(page.locator("#access-denied")).to_be_hidden()
    expect(page.locator('.nav a[href="ingest.html"]')).to_be_visible()
    expect(page.locator("#detailbtn")).to_be_visible()

    install_api_mocks(page, user=USER_MEMBER)     # 後掛けの route が優先される
    page.goto(f"{web_base_url}/ingest.html")
    expect(page.locator("#main-content")).to_be_hidden()
    expect(page.locator("#access-denied")).to_be_visible()
    expect(page.locator("#access-denied")).to_contain_text("管理者権限が必要です")
    expect(page.locator('.nav a[href="ingest.html"]')).to_have_count(0)
    expect(page.locator("#detailbtn")).to_be_hidden()

    page.route("**/auth/me", lambda route: route.fulfill(status=500, body="{}"))
    page.goto(f"{web_base_url}/ingest.html")
    expect(page.locator("#main-content")).to_be_hidden()
    expect(page.locator("#access-denied")).to_be_visible()
    expect(page.locator("#detailbtn")).to_be_hidden()


def test_importance_is_not_shown_even_if_the_response_carries_it(page, web_base_url):
    """重要度は画面に使わない＝応答に重要度の欄があっても、バッジ・列・警告バナーは出ない。"""
    preview_with_importance = {**PREVIEW, "importance_diagnostics": [
        {"config_path": "4期/02_設計/_重要度.txt", "line": 3, "column": 1, "code": "invalid_value", "message": "x"},
    ], "documents": [
        ({**d, "importance": "高", "importance_reason": "税制改正の一次資料"}
         if d["name"] == "4期/02_設計/01_基本設計/税計算仕様書.md" else d)
        for d in PREVIEW["documents"]
    ]}
    _open(page, web_base_url, preview=preview_with_importance)
    for folder in ("4期", "4期/02_設計", "4期/02_設計/01_基本設計"):
        page.locator(f'#rows button[data-open-folder="{folder}"]').click()

    expect(page.locator("#rows tr", has_text="税計算仕様書.md")).to_be_visible()
    expect(page.locator(".impbadge")).to_have_count(0)
    expect(page.locator("#impdiag")).to_have_count(0)
    expect(page.locator("thead")).not_to_contain_text("重要度")


def test_detail_overlay_shows_why_graph_is_not_built(page, web_base_url):
    """要素・関係を組み立てていないとき（取り込み中など）は、詳細の画面に理由を出し、記録の無い件数は「不明」と出す。"""
    note = "取り込み中のため、要素と関係の詳細は取り込みが終わってから表示します。"
    graph = {**PREVIEW_GRAPH, "graph_note": note, "entities": [], "relations": [], "issues": [],
             "counts": {"entities": 120, "relations": None, "deprecated": None, "hidden": None, "documents": 3}}
    _open(page, web_base_url, graph=graph)
    page.locator("#detailbtn").click()
    bar = page.locator("#pv-bar")
    expect(bar).to_contain_text("120")
    expect(bar).to_contain_text("不明")
    expect(bar).to_contain_text(note)
    expect(bar).not_to_contain_text("廃止/隠し")


def test_detail_overlay_lists_entities_and_relations_from_graph(page, web_base_url):
    """「詳細（管理）」を開いたときだけ関係の取得を呼び、要素と関係を一覧に出す（資料の一覧を開くだけでは呼ばない）。"""
    calls = []
    page.on("request", lambda r: calls.append(r.url) if "/ingest/preview/graph" in r.url else None)
    _open(page, web_base_url)
    expect(page.locator("#rows")).to_contain_text("4期")
    assert calls == []

    page.locator("#detailbtn").click()
    expect(page.locator("#pv-ents .ent", has_text="TAX-RATE")).to_contain_text("解析: COBOL")
    expect(page.locator("#pv-rels")).to_contain_text("DOCUMENTS")
    assert len(calls) == 1


def test_detail_overlay_shows_plain_error_when_graph_fails(page, web_base_url):
    """「詳細（管理）」で関係の取得に失敗したら、読み込み中のまま止めず平文で出す。"""
    _open(page, web_base_url)
    _route_json(page, "**/ingest/preview/graph**", {"detail": "取り込み状況を読み込めませんでした"}, 503)
    page.locator("#detailbtn").click()
    bar = page.locator("#pv-bar")
    expect(bar).to_contain_text("関係を取得できません")
    expect(bar.locator(".spinner")).to_have_count(0)


def test_partial_folder_scan_and_pending_list_are_shown_in_plain_words(page, web_base_url):
    """フォルダの走査が期限で止まったときはツリーの下に、一覧を出せないときは一覧の空欄にその理由を平文で出す。"""
    note = "まだ取り込みが終わっていないため、資料の一覧は取り込みのあとに出します。"
    _open(page, web_base_url, preview={**PREVIEW, "documents": [], "documents_note": note, "folders_partial": True})
    expect(page.locator("#tree")).to_contain_text("資料の無いフォルダは一部だけ確認しています")
    expect(page.locator("#rows")).to_contain_text(note)


def test_folder_tree_starts_collapsed_and_opens_on_click(page, web_base_url):
    """ツリーは最上位だけを出して閉じておき、行で範囲を選んで開く。▸ は範囲を変えずに開閉する。"""
    doc = {**_doc("製品A/設計/詳細/画面.xlsx"), "folder": "製品A/設計/詳細"}
    _open(page, web_base_url, preview={**PREVIEW, "documents": [doc], "folders": []})
    tree = page.locator("#tree")
    def row(name):
        return tree.locator(".tnode", has_text=name)

    expect(row("製品A")).to_have_count(1)
    expect(row("設計")).to_have_count(0)

    row("製品A").click()
    expect(page.locator("#count")).to_contain_text("範囲: 製品A")
    expect(row("設計")).to_have_count(1)
    expect(row("詳細")).to_have_count(0)

    row("設計").locator("[data-tree-toggle]").click()
    expect(row("詳細")).to_have_count(1)
    expect(page.locator("#count")).not_to_contain_text("製品A/設計")

    row("製品A").click()
    expect(row("設計")).to_have_count(0)

    page.locator("#rows button[data-open-folder='製品A/設計']").click()
    expect(row("詳細")).to_have_count(1)
    expect(row("設計")).to_have_class(re.compile(r"\bon\b"))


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


def test_resolve_settings_save_confirms_and_shows_warning(page, web_base_url):
    """資料の探し方の設定: 保存は確認してから送り、取り込み直しの案内と見つからない場所の警告を出す。"""
    records = _open(page, web_base_url)
    _open_tab(page, "setup")
    expect(page.locator("#resolvecard")).to_be_visible()
    page.wait_for_load_state("networkidle")              # 設定の読み込み（GET）が終わってから入力する
    page.once("dialog", lambda d: d.accept())
    page.locator("#rs-copy").fill("SystemA/COPYLIB")
    page.locator("#rs-save").click()
    expect(page.locator("#rs-msg")).to_contain_text("取り込み直しています")
    expect(page.locator("#rs-msg")).to_contain_text("SystemA/COPYLIB")
    assert records["resolve_settings_put"] == [{"copy_paths": ["SystemA/COPYLIB"], "path_aliases": {}, "name_rules": []}]


def test_unreflected_resolve_settings_stay_visible_after_reload(page, web_base_url):
    """未反映の設定は、状況の API が返す限り画面を開き直しても「更新が必要」と出続ける。"""
    _open(page, web_base_url, status={"resolve_settings_pending": True})
    expect(page.locator("#workerbanner")).to_contain_text("まだ反映されていません")


def test_folder_check_button_shows_three_levels_and_items(page, web_base_url):
    """「フォルダの置き方を点検」を押すと、3 段の件数と、合わない・注意を先にした項目の表が出る。"""
    check = {"root": "ProjectA", "ledger_at": "2026-11-05T01:02:03+00:00", "not_counted": ["未解決の参照を読めなかったため、点検していない。"],
             "summary": {}, "items": [
                 {"rule": "決まり1", "result": "合う", "path": "", "what": "PJ は root の直下にある", "treatment": "そのまま使う", "fix": "",
                  "count": 2, "examples": [], "extra": {}},
                 {"rule": "決まり4", "result": "注意", "path": "サブA", "what": "名前に番号がない", "treatment": "仮定つきで答える",
                  "fix": "名前に期の番号を付ける", "count": 1, "examples": ["サブA/共通"], "extra": {}},
                 {"rule": "決まり2", "result": "合わない", "path": "サブB", "what": "期が同じ高さにない", "treatment": "期として読まない",
                  "fix": "期のフォルダを同じ高さに並べる", "count": 1, "examples": [], "extra": {}}]}
    _open(page, web_base_url)
    _route_json(page, re.compile(r"/worlds/w1/folder-check(\?|$)"), check)
    _open_tab(page, "setup")
    page.locator("#chk-btn").click()
    out = page.locator("#chk-out")
    expect(out).to_contain_text("合わない 1 件")
    expect(out).to_contain_text("注意 1 件")
    expect(out).to_contain_text("合う 1 件")
    expect(out.locator("tbody tr").first).to_contain_text("サブB")
    expect(out).to_contain_text("期のフォルダを同じ高さに並べる")
    expect(out).to_contain_text("数えていないもの（1 件）")
    expect(out.locator("#chk-md")).to_have_attribute("href", re.compile(r"/worlds/w1/folder-check\?format=md$"))


def test_rules_tab_loads_on_open_and_its_dialog_does_not_clash_with_the_folder_picker(page, web_base_url):
    """「優先と除外」は、タブを開いたとき（または #rules で開いたとき）だけ読み込む。保存の確認小窓とフォルダ選択の小窓は
    同じ名前の部品を共有せず、どちらを開いてももう一方が開きっぱなしにならない。"""
    records = _open(page, web_base_url)
    expect(page.locator("#rows")).to_contain_text("4期")
    assert records["path_rules_get"] == []                       # 画面を開いただけでは読まない（読むと書き込むことがある）
    expect(page.locator("#tab-rules")).to_be_hidden()

    _open_tab(page, "rules")
    expect(page.locator("#rules-tree")).to_contain_text("README.md")
    assert len(records["path_rules_get"]) == 1
    expect(page.locator("#rules-dot")).to_be_hidden()

    page.locator('[data-set="README.md"]').select_option("exclude")
    expect(page.locator("#rules-dot")).to_be_visible()            # 保存していない変更がある印
    page.locator("#savebtn").click()
    expect(page.locator("#rules-ovl")).to_be_visible()
    expect(page.locator("#ovl")).to_be_hidden()
    page.locator("#okbtn").click()
    expect(page.locator("#rules-ovl")).to_be_hidden()
    expect(page.locator("#rules-dot")).to_be_hidden()
    assert records["path_rules_put"] == [
        {"world": "w1", "rules": [{"path": "README.md", "kind": "exclude", "outside_scope": False}]}]

    page.goto(f"{web_base_url}/ingest.html?from=old#rules")
    expect(page.locator("#tab-rules")).to_be_visible()
    expect(page.locator("#rules-tree")).to_contain_text("README.md")
    assert len(records["path_rules_get"]) == 2

    _route_json(page, "**/worlds", {"worlds": []})                # 未登録: 登録カードのフォルダ選択の小窓
    page.goto(f"{web_base_url}/ingest.html?unregistered=1")
    page.locator("#pickbtn").click()
    expect(page.locator("#ovl")).to_have_class(re.compile(r"\bopen\b"))
    expect(page.locator("#ovl")).to_be_visible()
    expect(page.locator("#rules-ovl")).to_be_hidden()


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


_MARK_RULES = [{"path": "4期/02_設計", "kind": "priority", "outside_scope": True},
               {"path": "4期/03_開発/01_ソース/BILLGEN.cbl", "kind": "exclude", "outside_scope": False}]


def test_status_table_marks_own_and_inherited_rules_without_reading_the_rules_api(page, web_base_url):
    """表の行に、自分に付いた印と親から受けた印が出る。画面を開いただけでは設定の API を呼ばない（呼ぶと設定を書き換えることがある）。
    「優先と除外」タブで変えて保存すると、戻った表の印が変わる。"""
    records = _open(page, web_base_url, path_rules=_MARK_RULES)
    page.locator("#q").fill("税計算")
    inherited = page.locator("#rows tr", has_text="税計算仕様書.md")
    expect(inherited.locator(".pill.pri")).to_have_text("優先")
    expect(inherited.locator(".pill.pri")).to_have_attribute("title", re.compile("親の「02_設計」に従います"))
    expect(inherited.locator(".pill.pri")).to_have_attribute("title", re.compile("範囲の外でも読みます"))
    page.locator("#q").fill("BILLGEN")
    expect(page.locator("#rows tr", has_text="BILLGEN.cbl").locator(".pill.exc")).to_have_text("除外")
    assert records["path_rules_get"] == []

    _open_tab(page, "rules")
    expect(page.locator("#rules-tree")).to_contain_text("README.md")
    page.locator("#rules-q").fill("BILLGEN")
    page.locator('[data-set="4期/03_開発/01_ソース/BILLGEN.cbl"]').select_option("none")
    page.locator("#savebtn").click()
    page.locator("#okbtn").click()
    expect(page.locator("#rules-ovl")).to_be_hidden()
    _open_tab(page, "status")
    expect(page.locator("#rows tr", has_text="BILLGEN.cbl")).to_be_visible()
    expect(page.locator("#rows tr", has_text="BILLGEN.cbl").locator(".pill")).to_have_count(0)
    page.locator("#q").fill("税計算")
    expect(page.locator("#rows tr", has_text="税計算仕様書.md").locator(".pill.pri")).to_have_text("優先")


def test_setting_button_reveals_the_row_even_when_it_is_not_on_the_first_page_and_filters_are_on(page, web_base_url):
    """表の「設定」を押すと「優先と除外」タブへ移り、1 ページ目に無いファイルでも、絞り込み中でも、その行が見えて設定欄に焦点が行く。"""
    target = "4期/02_設計/01_基本設計/税計算仕様書.md"

    def files(route):
        folder = (re.search(r"folder=([^&]*)", route.request.url) or [None, ""])[1]
        from urllib.parse import unquote
        folder = unquote(folder)
        if folder == "4期/02_設計/01_基本設計":
            _fulfill(route, {"folder": folder, "files": ["4期/02_設計/01_基本設計/a.md"], "truncated": False,
                             "total": 2, "next_offset": 1})
        else:
            _fulfill(route, {"folder": folder, "files": [], "truncated": False, "total": 0, "next_offset": None})

    records = _open(page, web_base_url)
    page.route("**/admin/path-rules/files**", files)
    _open_tab(page, "rules")
    page.locator('.filterchip[data-f="pri"]').click()
    page.locator("#rules-q").fill("zzz")
    _open_tab(page, "status")
    page.locator("#q").fill("税計算")
    page.locator("#rows tr", has_text="税計算仕様書.md").locator("[data-rule-goto]").click()
    expect(page.locator("#tab-rules")).to_be_visible()
    row = page.locator("#rules-tree [data-row]").filter(has=page.locator(f'select[data-set="{target}"]'))
    expect(row).to_have_class(re.compile(r"\breveal\b"))
    expect(row.locator("select[data-set]")).to_be_focused()
    expect(page.locator("#rules-q")).to_have_value("")
    assert len(records["path_rules_get"]) == 2   # タブに入るたびに 1 回


def test_folder_setting_button_does_not_open_the_folder_and_is_absent_for_empty_folders(page, web_base_url):
    """フォルダの行の「設定」はフォルダを開かずタブだけ移す。資料が 0 件のフォルダの行には出さない。"""
    _open(page, web_base_url, preview={**PREVIEW, "folders": ["4期/空き"]})
    folder = page.locator('tr.folderrow[data-open-folder="4期"]')
    folder.locator("[data-rule-goto]").click()
    expect(page.locator("#tab-rules")).to_be_visible()
    expect(page.locator('#rules-tree [data-row="4期"]')).to_have_class(re.compile(r"\breveal\b"))
    _open_tab(page, "status")
    expect(page.locator("#count")).not_to_contain_text("範囲:")
    expect(folder).to_be_visible()

    folder.locator("button", has_text="開く").click()
    expect(page.locator("#count")).to_contain_text("範囲: 4期")
    expect(page.locator('tr.folderrow[data-open-folder="4期/02_設計"] [data-rule-goto]')).to_have_count(1)
    expect(page.locator('tr.folderrow[data-open-folder="4期/空き"]')).to_be_visible()
    expect(page.locator('tr.folderrow[data-open-folder="4期/空き"] [data-rule-goto]')).to_have_count(0)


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
