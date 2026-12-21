from __future__ import annotations

import mock_api
import pytest
from _chat_page import DOC, ON, _answer_events, _ask, _clear_all_scope, _fulfill_json, _open, _send, expect
from mock_api import IMPACT_ANSWER, install_api_mocks


def test_chat_streams_answer_with_explicit_scope(page, web_base_url):
    records = _open(page, web_base_url)
    expect(page.locator("#messages")).to_contain_text("気になること")
    expect(page.locator("#scopesel")).to_be_visible()

    page.locator("#scopebtn").click()
    page.locator("#scopepanel [data-toggle='4期']").click()
    page.locator("#scopepanel [data-toggle='4期/02_設計']").click()
    page.locator("#scopepanel [data-scope='4期/02_設計/01_基本設計']").click()
    expect(page.locator("#scopelabel")).to_have_text("01_基本設計")

    _ask(page)
    expect(page.locator("#flow")).to_contain_text("グラフ検索")
    expect(page.locator("#flow")).to_contain_text("MCP graph_neighbors")
    expect(page.locator("#messages")).to_contain_text("影響範囲分析")
    expect(page.locator("#messages")).to_contain_text("TAXCALC")
    expect(page.locator("#messages")).to_contain_text("出典")
    body = records["turn_starts"][-1]
    assert "knowledge" not in body and "scope_all" not in body
    assert body["personal"] is False
    assert body["scope_paths"] == ["4期/02_設計/01_基本設計"]
    assert records["turn_stream_urls"], "GET /chat/turns/{turn_id}/stream が呼ばれていない"

    rows = page.locator("#messages .ilist li")
    expect(rows).to_have_count(2)
    expect(rows.nth(0)).to_contain_text("TAXCALC")
    expect(rows.nth(0)).to_contain_text("解析: COBOL")
    expect(rows.nth(1)).to_contain_text("請求機能")
    expect(rows.nth(1)).not_to_contain_text("解析:")

    expect(page.locator("#flow .fchip")).to_contain_text("消費税率")
    expect(page.locator("#flow")).to_contain_text("再検索: 税率 改定")
    hist = page.locator("#flow .fhist")
    expect(hist).to_be_visible()
    expect(hist).to_contain_text("履歴 2")
    expect(hist).to_have_attribute("aria-expanded", "false")
    hist.click()
    expect(hist).to_have_attribute("aria-expanded", "true")
    expect(page.locator("#flow .fhist-list")).to_contain_text("検索: 消費税率")
    hist.click()
    expect(hist).to_have_attribute("aria-expanded", "false")

    expect(page.locator(".created-files")).to_have_count(0)
    expect(page.locator("#flow")).not_to_contain_text("進め方を計画")
    expect(page.locator(".usage-sub-meta")).to_have_count(0)
    refs = page.locator(".ref-unknown")
    expect(refs.locator("summary")).to_contain_text("記録不足で分類できない資料")
    refs.locator("summary").click()
    expect(refs.locator(".ref-path")).to_have_text(DOC)
    with page.expect_download() as dl_info:
        refs.locator("a[data-dl]").click()
    assert dl_info.value.suggested_filename == "税計算仕様書.md"
    assert records["doc_downloads"], "/documents/download が呼ばれていない"

    page.locator("#inquiry-head").click()
    page.locator("#personaltoggle").click()
    _ask(page, "個人メモも見て影響を確認して")
    assert records["turn_starts"][-1]["personal"] is True


def test_impact_detail_explains_why_connected_in_plain_words(page, web_base_url):
    """影響の詳細を開くと「なぜつながっているか」が平文で出る（参照元の文書と行が複数・内部の値と確からしさの語は出ない）。"""
    _open(page, web_base_url)
    _ask(page)
    row = page.locator("#messages .ilist li").nth(0)
    row.locator(".top").click()
    why = row.locator(".why")
    expect(why).to_contain_text("なぜつながっているか")
    expect(why).to_contain_text("TAXCALC は TAX-RATE を COPY で取り込んでいます")
    expect(why).to_contain_text("参照元: 4期/03_開発/01_ソース/TAXCALC.cbl〔行 12〕 / 4期/03_開発/01_ソース/TAXCALC.cbl〔行 40〕 ほか 2 件")
    text = page.locator("#messages").inner_text()
    for word in ("確実", "要確認", "推定", "nearest_name", "via", "rule"):
        assert word not in text, word


def test_presumed_only_impact_uses_plain_words_without_grades(page, web_base_url):
    """構造の影響が無く資料から見つけた関連だけのとき、見出しと別枠に確からしさの語（確実・推定・要確認）が出ない。"""
    answer = {**IMPACT_ANSWER, "headline": "「税率」に構造的な依存は見つかりませんでしたが、資料から見つけた関連が 1件あります: TAXCALC など。",
              "data": {"items": [], "presumed": [{"category": "ソース", "name": "TAXCALC", "evidence": [{"doc": "d.md", "quote": "税率"}]}]}}
    _open(page, web_base_url, stream_events=_answer_events(answer))
    _ask(page)
    expect(page.locator("#messages")).to_contain_text("資料から見つけた関連")
    text = page.locator("#messages").inner_text()
    for word in ("確実", "要確認", "推定"):
        assert word not in text, word


@pytest.mark.parametrize("with_structure", [True, False])
def test_flow_candidates_are_folded_apart_from_structural_impact(page, web_base_url, with_structure):
    candidate = {"category": "ソース", "name": "REPORTGEN", "status": "active", "analyzer": "cobol",
                 "trace": ["REPORTGEN", "PROD.SALES.CALC", "SALESCALC"],
                 "evidence": [{"type": "FLOWS_TO", "via": "read_file", "doc": "gen1/REPORTGEN.cbl", "line": 10},
                              {"type": "FLOWS_TO", "via": "write_file", "doc": "gen1/SALESCALC.cbl", "line": 19}]}
    items = IMPACT_ANSWER["data"]["items"] if with_structure else []
    answer = {**IMPACT_ANSWER, "data": {"items": items, "candidates": [candidate]}}
    _open(page, web_base_url, stream_events=_answer_events(answer))
    _ask(page)
    section = page.locator("#messages .flow-candidates")
    expect(section).to_have_count(1)
    expect(section.locator("summary")).to_contain_text("データの流れの候補")
    expect(section.locator("li")).not_to_be_visible()
    expect(page.locator("#messages .ilist li")).to_have_count(len(items) + 1)
    section.locator("summary").click()
    expect(section.locator("li")).to_be_visible()
    expect(section.locator(".nm")).to_contain_text("REPORTGEN")
    section.locator(".top").click()
    expect(section.locator(".why")).to_contain_text("読み込んでいます")


def test_scope_panel_tree_toggle_and_filter(page, web_base_url):
    _open(page, web_base_url)
    page.locator("#scopebtn").click()

    expect(page.locator("#scopepanel [data-scope='4期']")).to_be_visible()
    expect(page.locator("#scopepanel [data-scope='4期/02_設計']")).to_have_count(0)
    expect(page.locator("#scopepanel [data-scope='4期/02_設計/01_基本設計']")).to_have_count(0)

    page.locator("#scopepanel [data-toggle='4期']").click()
    expect(page.locator("#scopepanel [data-scope='4期/02_設計']")).to_be_visible()
    expect(page.locator("#scopepanel [data-scope='4期/03_開発']")).to_be_visible()
    expect(page.locator("#scopepanel [data-scope='4期/02_設計/01_基本設計']")).to_have_count(0)
    expect(page.locator("#scopepanel [data-scope='4期']")).not_to_have_class(ON)
    expect(page.locator("#scopelabel")).to_have_text("全体")

    page.locator("#scopefilter").fill("ソース")
    target = page.locator("#scopepanel [data-scope='4期/03_開発/01_ソース']")
    expect(target).to_be_visible()
    expect(target).to_contain_text("03_開発")
    expect(page.locator("#scopepanel [data-scope='4期/02_設計']")).to_have_count(0)
    target.click()
    expect(page.locator("#scopelabel")).to_have_text("01_ソース")

    page.locator("#scopefilter").fill("")
    expect(page.locator("#scopepanel [data-scope='4期']")).to_be_visible()
    expect(target).to_be_visible()


def test_scope_panel_restores_deep_selection_visible_on_reopen(page, web_base_url):
    _open(page, web_base_url, "/chat.html?conv=117")
    expect(page.locator("#messages")).to_contain_text("TAXCALC")
    expect(page.locator("#scopelabel")).to_have_text("01_ソース")

    page.locator("#scopebtn").click()
    target = page.locator("#scopepanel [data-scope='4期/03_開発/01_ソース']")
    expect(target).to_be_visible()
    expect(target).to_have_class(ON)


def test_world_selector_persists_last_choice(page, web_base_url):
    install_api_mocks(page)
    two = {"worlds": ["w1", "w2"], "labels": {"w1": "販売管理", "w2": "在庫管理"}}
    page.route("**/world-options", lambda route: _fulfill_json(route, two))
    page.goto(f"{web_base_url}/chat.html")

    expect(page.locator(".verselect")).to_be_visible()
    expect(page.locator("#version")).to_have_value("w1")
    _clear_all_scope(page)
    page.locator("#version").select_option("w2")
    expect(page.locator("#scopelabel")).to_have_text("全体")
    expect(page.locator("#scopepanel [data-scope-all]")).to_have_class(ON)

    page.goto(f"{web_base_url}/chat.html")
    expect(page.locator("#version")).to_have_value("w2")

    page.route("**/world-options", lambda route: _fulfill_json(route, {"worlds": ["w1"], "labels": {"w1": "販売管理"}}))
    page.goto(f"{web_base_url}/chat.html")
    expect(page.locator("#version")).to_have_value("w1")


def test_world_selector_conversation_beats_saved_choice(page, web_base_url):
    install_api_mocks(page)
    two = {"worlds": ["w1", "w2"], "labels": {"w1": "販売管理", "w2": "在庫管理"}}
    page.route("**/world-options", lambda route: _fulfill_json(route, two))
    page.goto(f"{web_base_url}/chat.html")
    page.evaluate("localStorage.setItem('sherpa-world', 'w2')")

    page.goto(f"{web_base_url}/chat.html?conv=102")
    expect(page.locator("#messages")).to_contain_text("TAXCALC")
    expect(page.locator("#version")).to_have_value("w1")


def test_clearing_all_scope_omits_the_scope(page, web_base_url):
    records = install_api_mocks(page)
    page.route("**/config", lambda route: _fulfill_json(route, {"agent": "codex", "label": "Codex", "model": "gpt-5.5"}))
    page.goto(f"{web_base_url}/chat.html")

    expect(page.locator("#kbtoggle")).to_have_count(0)   # 資料参照のオン・オフは無い
    _clear_all_scope(page)

    _send(page, "税率の影響は？")
    body = records["turn_starts"][-1]
    assert "knowledge" not in body and "scope_all" not in body and "scope_paths" not in body   # 未選択は範囲を送らない
    assert "lens" not in body                                                                  # 調べ方も範囲を選んだときだけ送る


def test_scope_defaults_to_all_and_sends_scope_all(page, web_base_url):
    records = _open(page, web_base_url)

    expect(page.locator("#scopelabel")).to_have_text("全体")
    expect(page.locator("#scopepanel [data-scope-all]")).to_have_class(ON)
    _send(page, "税率の影響は？")
    body = records["turn_starts"][-1]
    assert body["scope_all"] is True and "scope_paths" not in body and body["lens"] == "investigate"


def test_no_world_has_no_all_scope(page, web_base_url):
    records = _open(page, web_base_url, world_options={"worlds": [], "labels": {}})
    expect(page.locator("#scopebtn")).to_be_disabled()
    expect(page.locator("#scopelabel")).to_have_text("未選択")
    expect(page.locator("#inquiry-sum")).not_to_contain_text("全体")
    page.locator("#personaltoggle").click()
    _send(page, "質問です")
    body = records["turn_starts"][-1]
    assert body["personal"] and "world" not in body
    assert "scope_all" not in body and "scope_paths" not in body


def test_wait_for_conversation_scope_before_sending(page, web_base_url):
    records = install_api_mocks(page)
    held = []
    page.route("**/conversations/117", lambda route: held.append(route))
    page.goto(f"{web_base_url}/chat.html?conv=117")
    expect(page.locator("#scopepanel [data-scope-all]")).to_have_count(1)
    expect(page.locator("#scopelabel")).to_have_text("未選択")
    _send(page, "確認です")
    expect(page.locator("#input")).to_have_value("確認です")
    assert not records["turn_starts"]
    held[0].fallback()
    expect(page.locator("#scopelabel")).to_have_text("01_ソース")
    page.locator("#send").click()
    body = records["turn_starts"][-1]
    assert body["conversation_id"] == 117 and body["scope_paths"] == ["4期/03_開発/01_ソース"]
    assert "scope_all" not in body


@pytest.mark.parametrize("removed", [False, True])
def test_confirmation_waits_for_its_shared_folder(page, web_base_url, removed):
    records = install_api_mocks(page)
    held = []
    page.route("**/world-options", lambda route: held.append(route))
    scope = {"world": "w2", "source": "explicit", "scope_paths": ["sample"]}
    question = {"interaction_id": "confirm-example", "mode": "single", "prompt": "確認しますか？",
                "options": [{"id": "yes", "label": "はい"}], "scope_paths": ["sample"]}
    if removed:
        question.update(scope_all=True, scope_paths=[])
        scope.update(scope_all=True, scope_paths=[])
    page.route("**/conversations/901", lambda route: _fulfill_json(route, {
        "conversation": {"id": 901, "title": "確認", "origin": "own", "version": "w2"},
        "messages": [{"role": "assistant", "answer": {"lens": "clarify", "question": question, "scope": scope}}],
    }))
    page.goto(f"{web_base_url}/chat.html?conv=901")
    page.locator("[data-qopt]").first.check()
    button = page.locator("[data-ask-submit]")
    button.click()
    expect(button).to_be_enabled()
    assert not records["turn_starts"]
    if removed:
        _fulfill_json(held[0], {"worlds": ["w1"]})
        expect(page.locator("#version")).to_have_value("w1")
        button.click()
        expect(button).to_be_enabled()
        assert not records["turn_starts"]
        return
    _fulfill_json(held[0], {"worlds": ["w1", "w2"]})
    expect(page.locator("#version")).to_have_value("w2")
    button.click()
    assert records["turn_starts"][-1]["world"] == "w2"
    assert records["turn_starts"][-1]["scope_paths"] == ["sample"]


def test_chat_welcome_examples_are_concrete_and_load_only_into_input(page, web_base_url):
    expected_examples = [
        "消費税率を変更すると、影響がありそうな箇所を教えてください。",
        "夜間バッチが異常終了しました。原因の候補を教えてください。",
        "消費税の端数処理の仕様を教えてください。",
        "登録されている資料の内容を要約した概要資料を作ってください。",
    ]
    records = _open(page, web_base_url)

    chips = page.locator(".example")
    expect(chips).to_have_count(4)
    texts = chips.locator(".exq").all_inner_texts()
    assert texts == expected_examples, f"質問例の文言または順序がずれている: {texts!r}"
    icons = set(chips.locator(".exarrow").all_inner_texts())
    assert icons == {"✎"}, f"アイコンが送信を連想させる記号（例: ↵）のままになっている: {icons}"

    for i, expected_text in enumerate(expected_examples):
        chips.nth(i).click()
        expect(page.locator("#input")).to_have_value(expected_text)
        assert records["turn_starts"] == [], f"チップ{i}のクリックだけで送信されている（読み込みのみのはず）"
        expect(page.locator(".msg.user")).to_have_count(0)


def test_chat_welcome_examples_use_admin_configured_content_when_set(page, web_base_url):
    custom_examples = ["在庫の締め処理はどうなっていますか？", "月次バッチの流れを教えてください。"]
    _open(page, web_base_url, settings={**mock_api.SETTINGS_RESP, "chat_examples": custom_examples})

    chips = page.locator(".example")
    expect(chips).to_have_count(len(custom_examples))
    expect(chips.locator(".exq")).to_have_text(custom_examples)
    chips.nth(0).click()
    expect(page.locator("#input")).to_have_value(custom_examples[0])


def test_chat_welcome_examples_hidden_when_admin_disabled(page, web_base_url):
    _open(page, web_base_url, settings={**mock_api.SETTINGS_RESP, "chat_examples": []})

    expect(page.locator(".example")).to_have_count(0)
    expect(page.locator(".headline")).to_contain_text("ようこそ Slouch へ")


@pytest.mark.parametrize("source, label", [("none", "未選択"), ("all", "全体")])
def test_new_conversation_resets_restored_scope_to_all(page, web_base_url, source, label):
    install_api_mocks(page)
    page.route("**/conversations/777", lambda route: _fulfill_json(route, {
        "conversation": {"id": 777, "title": "範囲の復元", "origin": "own", "version": "w1",
                         "read_only": False, "contains_personal_workspace": False},
        "messages": [
            {"role": "user", "content": "税率は？", "created_at": "2026-09-01T00:00:00+00:00"},
            {"role": "assistant", "content": "回答です", "answer": {"lens": "qa", "scope": {"world": "w1", "scope_paths": [], "source": source}},
             "trace": None, "created_at": "2026-09-01T00:00:05+00:00"},
        ],
    }))
    page.goto(f"{web_base_url}/chat.html")

    page.evaluate("(id) => window.__sherpaChatTest.openConversation(id)", 777)
    expect(page.locator("#scopebtn")).to_be_visible()
    expect(page.locator("#scopelabel")).to_have_text(label)

    page.locator("#newbtn").click()
    expect(page.locator("#scopelabel")).to_have_text("全体")


def test_chat_ime_composition_enter_does_not_send(page, web_base_url):
    records = _open(page, web_base_url)
    expect(page.locator("#messages")).to_contain_text("気になること")

    page.locator("#input").fill("へんかんちゅう")
    page.locator("#input").dispatch_event("keydown", {"key": "Enter", "keyCode": 229, "isComposing": True})
    page.wait_for_timeout(300)
    assert not records["turn_starts"], "変換確定の Enter で送信された"

    page.locator("#input").press("Enter")
    expect(page.locator("#messages")).to_contain_text("へんかんちゅう")
    assert records["turn_starts"]


def test_input_grows_with_long_text_and_returns_to_one_line_after_send(page, web_base_url):
    _open(page, web_base_url)
    box = page.locator("#input")
    one_line = box.evaluate("t => t.clientHeight")
    box.fill("\n".join(f"{i} 行目の長い依頼文です。" for i in range(12)))
    grown = box.evaluate("t => t.clientHeight")
    assert grown > one_line * 3
    assert grown <= page.evaluate("innerHeight") * 0.4 + 1   # 上限を超えたら欄の中でスクロールする
    page.locator("#send").click()
    expect(page.locator("#rt")).to_contain_text("完了")
    assert box.evaluate("t => t.clientHeight") == one_line
