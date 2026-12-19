from __future__ import annotations

import re

import pytest
from _chat_page import Q_IMPACT, _answer_events, _ask, _fulfill_json, _open, _open_conv, _send, expect
from mock_api import IMPACT_ANSWER, PLAN_ANSWER, PLAN_TRACE, install_api_mocks


def test_chat_row_click_opens_conversation_with_turn_stack_and_local_time(page, web_base_url):
    _open(page, web_base_url)
    dialogs = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))

    row = page.locator("[data-open='101']")
    expect(page.locator("#convlist")).to_contain_text("消費税率の相談")
    expect(row).to_contain_text("2026-07-01 18:00")
    expect(row).not_to_contain_text("09:00")
    row.click()

    expect(page.locator("#conv-title")).to_have_text("消費税率の相談")
    assert dialogs == [], f"行クリックで改名ダイアログが誤って開いた（クリック誤爆の再発）: {dialogs}"
    expect(page).to_have_url(re.compile(r"[?&]conv=101(&|$)"))

    turns = page.locator(".fturn")
    expect(turns).to_have_count(3)
    expect(turns.nth(0)).to_contain_text("消費税率を変えたい")
    expect(turns.nth(0)).to_contain_text("（記録なし）")
    expect(turns.nth(1)).to_contain_text("対象範囲はどこまでですか")
    expect(turns.nth(2)).to_contain_text("影響はどこまで及びますか")
    expect(page.locator("#rt")).to_contain_text("過去の記録")
    expect(turns.nth(2)).to_have_js_property("open", True)
    expect(turns.nth(1)).to_have_js_property("open", False)

    expect(page.locator("[data-showtrace]")).to_have_count(0)
    turns.nth(1).locator("summary").first.click()
    expect(page.locator("#fturn-1")).to_have_js_property("open", True)

    page.locator("#newbtn").click()
    expect(page).not_to_have_url(re.compile(r"[?&]conv="))


def test_chat_history_conversation_variants(page, web_base_url):
    _open(page, web_base_url)
    turns = page.locator(".fturn")

    _open_conv(page, 102)
    expect(turns).to_have_count(2)
    expect(turns.nth(0)).to_contain_text("それ、直して")
    expect(turns.nth(0)).to_contain_text("（記録なし）")
    expect(turns.nth(1)).to_contain_text("消費税率の変更点を直して")
    expect(turns.nth(1)).to_have_js_property("open", True)

    _open_conv(page, 103)
    expect(turns).to_have_count(1)
    expect(turns.nth(0)).to_contain_text("こんにちは")
    expect(turns.nth(0)).to_contain_text("（記録なし）")
    expect(page.locator("#flow")).not_to_contain_text("質問すると、考えた流れがここに流れます")

    _open_conv(page, 104)
    expect(turns).to_have_count(0)
    expect(page.locator("#flow")).to_contain_text("質問すると、考えた流れがここに流れます")

    _open_conv(page, 107)
    cards = page.locator(".askcard")
    expect(cards).to_have_count(2)
    answered = cards.nth(0)
    expect(answered).to_have_class(re.compile(r"\banswered\b"))
    expect(answered).to_contain_text("回答済み")
    expect(answered).to_contain_text("影響範囲")
    expect(answered.locator("[data-ask-submit]")).to_be_disabled()
    assert answered.locator("[data-qopt][data-label='影響範囲']").is_checked()
    operable = cards.nth(1)
    expect(operable).not_to_have_class(re.compile(r"\banswered\b"))
    expect(operable.locator("[data-ask-submit]")).to_be_enabled()
    expect(operable).not_to_contain_text("回答済み")

    _open_conv(page, 108)
    expect(page.locator(".askcard")).to_have_count(0)
    expect(page.locator("#messages")).to_contain_text("（確認のやり取り）")


def test_chat_history_load_renders_markdown_and_escapes_xss(page, web_base_url):
    _open(page, web_base_url)
    page.evaluate("window.__xss = 0")
    _open_conv(page, 105)

    headline = page.locator(".headline").last
    expect(headline.locator("strong")).to_have_count(2)
    expect(headline.locator("code", has_text="list_docs")).to_have_count(1)
    expect(headline.locator("ul li")).to_have_count(2)
    expect(headline.locator("pre.md-code")).to_have_count(2)
    expect(headline.locator("pre.md-code").first).to_contain_text("path_prefix=4期更改")

    expect(headline).to_contain_text("<img src=x onerror=alert(1)>")
    expect(headline).to_contain_text("[link](javascript:alert(1))")
    expect(headline.locator("pre.md-code").last).to_contain_text("</code></pre><img src=x onerror=window.__xss=1>")
    expect(headline).to_contain_text("&lt;img src=x onerror=window.__xss=2&gt;")
    expect(headline).to_contain_text("&amp;amp;")
    expect(headline.locator("img")).to_have_count(0)
    expect(headline.locator("a")).to_have_count(0)
    assert page.evaluate("window.__xss") == 0, "XSS ペイロードが実行された（onerror 発火）"


def test_chat_unopenable_conv_param_is_cleared(page, web_base_url):
    install_api_mocks(page)
    page.route("**/conversations/999", lambda r: _fulfill_json(r, {"detail": "会話が見つかりません"}, status=404))
    page.goto(f"{web_base_url}/chat.html?conv=999")

    expect(page).not_to_have_url(re.compile(r"[?&]conv="))
    expect(page.locator("#convlist")).to_contain_text("消費税率の相談")


def test_chat_conversation_row_click_opens_at_minimum_sidebar_width(page, web_base_url):
    install_api_mocks(page)
    page.add_init_script("localStorage.setItem('sherpa-cols', JSON.stringify({L:200,R:300}))")
    dialogs = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
    page.goto(f"{web_base_url}/chat.html")

    expect(page.locator("#convlist")).to_contain_text("消費税率の相談")
    row = page.locator("[data-open='101']")
    box = row.bounding_box()
    assert box["width"] < 200, f"サイドバー最小幅の再現に失敗（行幅 {box['width']}px）"
    row.hover()

    cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    hit = page.evaluate(f"document.elementFromPoint({cx},{cy})?.className || ''")
    assert "cact" not in hit, f"狭幅でも行中心がボタンに当たっている（誤爆再発）: {hit!r}"

    row.click()
    expect(page.locator("#conv-title")).to_have_text("消費税率の相談")
    assert dialogs == [], f"狭幅サイドバーで行クリックが改名ダイアログを誤って開いた: {dialogs}"


def test_chat_share_dialog_create_and_extend(page, web_base_url):
    records = _open(page, web_base_url)
    _ask(page)

    page.locator("#sharebtn").click()
    expect(page.locator("#share-overlay")).to_be_visible()
    expect(page.locator("#share-days")).to_have_value("30")
    expect(page.locator("#share-days option")).not_to_contain_text(["無期限"])
    page.locator("[data-share-extend='77']").click()
    expect(page.locator("#toast")).to_contain_text("30日後")
    assert records["share_extend"] == [("/conversation-shares/77/extend", {"days": 30})]

    page.locator("#share-invitees").fill("sato tanaka")
    page.locator("#share-days").select_option("3")
    page.locator("#share-submit").click()
    expect(page.locator("#share-result")).to_be_visible()
    expect(page.locator("#share-url-val")).to_contain_text("/share/conversations/share-token-101")
    assert records["share_create"][-1]["invitee_user_ids"] == ["sato", "tanaka"]
    assert "expires_at" in records["share_create"][-1]


def test_chat_share_dialog_autocomplete_chips_and_free_text_combine(page, web_base_url):
    records = _open(page, web_base_url)
    _ask(page)

    page.locator("#sharebtn").click()
    expect(page.locator("#share-overlay")).to_be_visible()
    invitees = page.locator("#share-invitees")
    suggest = page.locator("#share-invitee-suggest")
    chips = page.locator("#share-invitee-chips .invitee-chip")

    invitees.fill("tana")
    expect(suggest).to_be_visible()
    expect(suggest).to_contain_text("田中 花子")
    assert records["users_suggest"][-1] == "tana"
    page.locator("[data-pick-invitee]", has_text="田中 花子").first.click()
    expect(suggest).to_be_hidden()
    expect(chips).to_have_count(1)
    expect(chips.first).to_contain_text("田中 花子")
    expect(invitees).to_have_value("")

    invitees.fill("yamada")
    expect(suggest).to_contain_text("山田 太郎")
    invitees.press("ArrowDown")
    invitees.press("Enter")
    expect(chips).to_have_count(2)
    expect(chips.nth(1)).to_contain_text("山田 太郎")
    expect(suggest).to_be_hidden()
    chips.nth(1).locator("button").click()
    expect(chips).to_have_count(1)

    invitees.fill("freeuser1, freeuser2")
    page.locator("#share-submit").click()
    expect(page.locator("#share-result")).to_be_visible()
    assert set(records["share_create"][-1]["invitee_user_ids"]) == {"tanaka", "freeuser1", "freeuser2"}


def test_chat_uploads_file_to_personal_workspace(page, web_base_url, tmp_path):
    records = _open(page, web_base_url)
    upload = tmp_path / "chat-note.md"
    upload.write_text("個人メモです\n", encoding="utf-8")

    page.locator("#chat-file-input").set_input_files(str(upload))
    expect(page.locator("#chat-upload-status")).to_contain_text("chat-note.md")
    expect(page.locator("#chat-upload-status")).to_contain_text("個人ワークスペース")
    assert records["workspace_uploads"][-1]["filename"] == "chat-note.md"


def test_export_and_font_menus(page, web_base_url):
    _open(page, web_base_url)

    expect(page.locator("dialog.save-chat")).to_be_hidden()
    page.locator("#exportbtn").click()
    expect(page.locator("dialog.save-chat")).to_be_visible()
    items = page.locator("dialog.save-chat option")
    expect(items).to_have_count(4)
    expect(items).to_have_text(["Markdown", "テキスト", "JSON", "PDF（印刷で保存）"])
    page.keyboard.press("Escape")
    expect(page.locator("dialog.save-chat")).to_be_hidden()

    expect(page.locator("#fontmenu")).to_be_hidden()
    page.locator("#fontbtn").click()
    expect(page.locator("#fontmenu")).to_be_visible()
    page.locator("#fontmenu [data-fs='大']").click()
    expect(page.locator("#fontmenu")).to_be_hidden()
    expect(page.locator("#messages")).to_have_css("font-size", "18px")


def _open_brain_menu(page):
    page.locator("#brainbadge").click()
    expect(page.locator("#brainmenu")).to_be_visible()


def _pick_brain(page, exec_id):
    _open_brain_menu(page)
    page.locator(f"#brainmenu [data-exec='{exec_id}']").click()


def test_brain_menu_lists_two_constructs_and_switching_puts_settings(page, web_base_url):
    records = _open(page, web_base_url)

    expect(page.locator("#brainmenu")).to_be_hidden()
    _open_brain_menu(page)
    expect(page.locator("#brainmenu [data-exec]")).to_have_count(2)
    expect(page.locator("#brainmenu [data-exec='simple']")).to_have_count(0)
    expect(page.locator(".bm-model")).to_contain_text("管理画面")
    expect(page.locator("#bm-modeltest")).to_have_count(0)

    page.locator("#brainmenu [data-exec='codex_ollama']").click()
    assert records["settings_put"][-1]["agent"] == "codex"
    assert records["settings_put"][-1]["codex_model_provider"] == "ollama"
    expect(page.locator("#bm-modelinput")).to_have_count(0)
    expect(page.locator("#bm-modeltest")).to_have_count(0)
    expect(page.locator(".bm-model")).to_contain_text("管理画面")


def test_chat_html_static_assets_load_without_failure(page, web_base_url):
    from urllib.parse import urlparse

    install_api_mocks(page)
    origin_host = urlparse(web_base_url).hostname
    failures = []

    def _on_response(resp):
        if urlparse(resp.url).hostname != origin_host or urlparse(resp.url).path == "/favicon.ico":
            return
        if resp.status >= 400:
            failures.append(f"status {resp.status}: {resp.url}")

    page.on("requestfailed", lambda req: failures.append(f"requestfailed: {req.url} ({req.failure})"))
    page.on("response", _on_response)
    page.goto(f"{web_base_url}/chat.html")
    page.wait_for_load_state("networkidle")
    assert not failures, "\n".join(failures)
    assert page.evaluate("!!window.__sherpaChatTest"), (
        "window.__sherpaChatTest が無い＝chat.js module グラフの評価が失敗している"
        "（import 解決失敗・構文エラー等）"
    )


def test_chat_sub_planner_plan_and_usage_subs_render_live_and_from_history(page, web_base_url):
    _open(page, web_base_url,
          stream_events=[*PLAN_TRACE, *_answer_events(PLAN_ANSWER)])
    _send(page, Q_IMPACT)

    expect(page.locator("#flow")).to_contain_text("進め方を計画")
    expect(page.locator("#flow")).to_contain_text("資料を検索（語句そのまま）")
    expect(page.locator("#flow")).to_contain_text("関係グラフを照会")
    expect(page.locator("#messages")).to_contain_text("影響範囲分析")

    sub_meta = page.locator(".usage-sub-meta")
    expect(sub_meta).to_have_count(1)
    expect(sub_meta.locator("summary")).to_contain_text("下調べの使用量（2件）")
    expect(sub_meta.locator(".usage-detail")).to_be_hidden()
    sub_meta.locator("summary").click()
    expect(sub_meta.locator(".usage-detail")).to_be_visible()
    expect(sub_meta).to_contain_text("researcher: 入力 1,234 / 出力 567 トークン")
    expect(sub_meta).to_contain_text("reviewer: 入力 89 / 出力 45 トークン")

    _open_conv(page, 109)
    turns = page.locator(".fturn")
    expect(turns).to_have_count(1)
    expect(turns.first).to_have_js_property("open", True)
    for label in ("進め方を計画", "意図を特定", "資料を検索（語句そのまま）", "関係グラフを照会"):
        expect(turns.first).to_contain_text(label)
    expect(sub_meta).to_have_count(1)
    sub_meta.locator("summary").click()
    expect(sub_meta).to_contain_text("researcher: 入力 1,234 / 出力 567 トークン")
    expect(sub_meta).to_contain_text("reviewer: 入力 89 / 出力 45 トークン")


def _usage(provider, model, inp, cached, out, local):
    return {"provider": provider, "model": model, "input_tokens": inp, "cached_input_tokens": cached,
            "output_tokens": out, "reasoning_output_tokens": 0, "is_local": local}


_BREAKDOWN_PARENT = {"input_tokens": 800, "cached_input_tokens": 200, "output_tokens": 100,
                     "reasoning_output_tokens": 0}


@pytest.mark.parametrize("usage, summary, summary_without, shown, hidden", [
    (_usage("openai", "gpt-5.5", 12000, 9000, 2000, "cloud"),
     "3k in（+9k cache） / 2k out", None,
     ["入力トークン: 12,000", "実入力 3,000・キャッシュ 9,000"], []),
    (_usage("ollama", "qwen2.5", 5000, None, 800, "local"),
     "5k in / 800 out", "cache", ["入力トークン: 5,000"], ["キャッシュ"]),
    (_usage("openai", "gpt-5.5", 400, 0, 60, "cloud"),
     "400 in / 60 out", "cache", [], []),
    ({**_usage("codex", "qwen2.5", 1100, 250, 160, "local"), "codex_usage_breakdown": {   # 古い回答の子の内訳は出さない
        "parent": _BREAKDOWN_PARENT,
        "children": {"input_tokens": 300, "cached_input_tokens": 50, "output_tokens": 60,
                     "reasoning_output_tokens": 0},
        "children_found": 2, "children_missing": 1}},
     None, None, ["入力トークン: 1,100"], ["本体: 入力", "下調べ役"]),
])
def test_chat_usage_meta_cache_and_breakdown(page, web_base_url, usage, summary, summary_without, shown, hidden):
    _open(page, web_base_url, stream_events=_answer_events({**IMPACT_ANSWER, "usage": usage}))
    _ask(page, "消費税率とは？")

    usage_meta = page.locator(".usage-meta")
    expect(usage_meta).to_have_count(1)
    expect(usage_meta.locator(".usage-detail")).to_be_hidden()
    expect(usage_meta.locator("summary")).to_have_text("トークン使用量")
    usage_meta.locator("summary").click()
    expect(usage_meta.locator(".usage-detail")).to_be_visible()
    if summary:
        expect(usage_meta.locator("summary + div")).to_have_text(summary)
    if summary_without:
        expect(usage_meta.locator("summary + div")).not_to_contain_text(summary_without)
    for text in shown:
        expect(usage_meta).to_contain_text(text)
    for text in hidden:
        expect(usage_meta).not_to_contain_text(text)
