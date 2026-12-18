"""チャットの画面の回答の種類（調べる／作る）のボタン・送る値・復元・表示名・書き出しを、今の見た目と動きのまま固定する。"""
from __future__ import annotations

import json
import re
import time

import pytest

import mock_api
from mock_api import install_api_mocks

expect = pytest.importorskip("playwright.sync_api").expect

ON = re.compile(r"\bon\b")
SSE = {"Content-Type": "text/event-stream"}
_CODEX = {**mock_api.SETTINGS_RESP, "agent": "codex", "construct_id": "codex_openai"}
_SCOPE = {"world": "w1", "scope_paths": [], "source": "all"}


def _open(page, base, path="/chat.html", setup=None, **mocks):
    mocks.setdefault("settings", _CODEX)
    records = install_api_mocks(page, **mocks)
    if setup:
        setup()   # 後から足した route が先に効く
    page.goto(f"{base}{path}")
    return records


def _pick_all_scope(page):
    """範囲は既定が未選択（共有資料を見ない）。調べ方・深さ・検索経路は範囲を選んだときだけ送られるため、全体を明示で選ぶ。"""
    page.locator("#scopebtn").click()
    page.locator("#scopepanel [data-scope-all]").click()
    expect(page.locator("#scopelabel")).to_have_text("全体")
    page.locator("#scopebtn").click()


def _send(page, text):
    page.locator("#input").fill(text)
    page.locator("#send").click()


def _ask(page, text="質問です"):
    _send(page, text)
    expect(page.locator("#rt")).to_contain_text("完了")


def _sse_body(events):
    return "".join(f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events)


def _answer(lens, **extra):
    a = {"headline": f"{lens or 'なし'}の回答です。", "scope": dict(_SCOPE), "data": {}, **extra}
    if lens is not None:
        a["lens"] = lens
    return a


def _conv(cid, answers):
    msgs = []
    for i, a in enumerate(answers):
        msgs.append({"role": "user", "content": f"質問{i}", "created_at": "2026-08-31T10:00:00+00:00"})
        msgs.append({"role": "assistant", "answer": a, "trace": None, "created_at": "2026-08-31T10:00:10+00:00"})
    return {"conversation": {"id": cid, "title": "種類の会話", "origin": "own", "version": "v1",
                             "read_only": False, "contains_personal_workspace": False},
            "messages": msgs}


def _route_conv(page, cid, answers):
    body = json.dumps(_conv(cid, answers), ensure_ascii=False)
    page.route(f"**/conversations/{cid}", lambda route: route.fulfill(
        status=200, content_type="application/json", body=body))


def _lens_buttons(page):
    return page.locator("#lens-seg .segbtn")


def _on_lens(page):
    btns = _lens_buttons(page)
    return [b.get_attribute("data-lens") for b in btns.all() if ON.search(b.get_attribute("class") or "")]


# ===== ボタン =====

def test_lens_buttons_values_labels_and_initial(page, web_base_url):
    _open(page, web_base_url)
    btns = _lens_buttons(page)
    expect(btns).to_have_count(2)
    assert [b.get_attribute("data-lens") for b in btns.all()] == ["investigate", "author"]
    assert [b.get_attribute("type") for b in btns.all()] == ["button", "button"]
    assert btns.all_text_contents() == ["調べる", "作る"]
    expect(btns.nth(0)).to_have_class(ON)
    expect(btns.nth(1)).not_to_have_class(ON)
    expect(page.locator("#docfocustoggle")).to_be_enabled()
    expect(page.locator("#inquiry-sum")).to_have_text(re.compile(r"^調べる · 未選択 · 標準"))   # 範囲の既定は未選択


def test_author_disables_doc_focus_and_sends_author(page, web_base_url):
    records = _open(page, web_base_url)
    _pick_all_scope(page)
    page.locator("#docfocustoggle").click()
    expect(page.locator("#docfocustoggle")).to_have_class(ON)
    _lens_buttons(page).nth(1).click()
    expect(_lens_buttons(page).nth(1)).to_have_class(ON)
    expect(_lens_buttons(page).nth(0)).not_to_have_class(ON)
    expect(page.locator("#docfocustoggle")).to_be_disabled()
    expect(page.locator("#docfocustoggle")).not_to_have_class(ON)
    expect(page.locator("#inquiry-sum")).to_have_text(re.compile(r"^作る · 全体 · 標準"))
    expect(page.locator("#inquiry-chip-label")).to_have_text(re.compile(r"^作る · 全体 · 標準"))
    _ask(page)
    body = records["turn_starts"][-1]
    assert body["lens"] == "author"
    assert "doc_focus" not in body


def test_investigate_with_doc_focus_sends_doc_focus(page, web_base_url):
    records = _open(page, web_base_url)
    _pick_all_scope(page)
    _ask(page, "一つ目")
    assert records["turn_starts"][-1]["lens"] == "investigate"
    assert "doc_focus" not in records["turn_starts"][-1]
    page.locator("#inquiry-head").click()
    page.locator("#docfocustoggle").click()
    expect(page.locator("#inquiry-sum")).to_have_text(re.compile(r"^調べる · 全体 · 資料中心 · 標準"))
    _ask(page, "二つ目")
    body = records["turn_starts"][-1]
    assert body["lens"] == "investigate"
    assert body["doc_focus"] is True


def test_author_then_back_to_investigate_restores_doc_focus(page, web_base_url):
    records = _open(page, web_base_url)
    _pick_all_scope(page)
    page.locator("#docfocustoggle").click()
    _lens_buttons(page).nth(1).click()
    _lens_buttons(page).nth(0).click()
    expect(page.locator("#docfocustoggle")).to_be_enabled()
    expect(page.locator("#docfocustoggle")).to_have_class(ON)
    _ask(page)
    assert records["turn_starts"][-1]["lens"] == "investigate"
    assert records["turn_starts"][-1]["doc_focus"] is True


# ===== 復元 =====

@pytest.mark.parametrize("answer_extra, scope_extra, expected", [
    ({"lens": "investigate", "how": {"mode": "author"}}, {}, "author"),
    ({"lens": "qa", "how": {"mode": "investigate"}}, {}, "investigate"),
    ({"lens": "impact"}, {"lens_source": "explicit"}, "investigate"),
    ({"lens": "author"}, {"lens_source": "explicit"}, "author"),
    ({"lens": "impact"}, {"lens_source": "slash", "lens_block": "author"}, "author"),
    ({"lens": "author"}, {"lens_source": "slash", "lens_block": "qa"}, "investigate"),
    ({"lens": "author"}, {"lens_source": "slash"}, "investigate"),
    ({"lens": "author"}, {}, "investigate"),
    ({"lens": "constructor"}, {"lens_source": "explicit"}, "investigate"),
])
def test_restore_lens_from_conversation(page, web_base_url, answer_extra, scope_extra, expected):
    a = {**_answer(None), **answer_extra}
    a["scope"] = {**_SCOPE, **scope_extra}
    _open(page, web_base_url, "/chat.html?conv=9001", setup=lambda: _route_conv(page, 9001, [a]))
    expect(page.locator("#conv-title")).to_have_text("種類の会話")
    expect(page.locator(f"#lens-seg [data-lens='{expected}']")).to_have_class(ON)
    assert _on_lens(page) == [expected]


@pytest.mark.parametrize("answer_extra, scope_extra, expected", [
    ({"lens": "investigate", "how": {"mode": "author"}}, {}, "author"),
    ({"lens": "impact"}, {"lens_source": "explicit"}, "investigate"),
])
def test_restore_lens_after_world_options_arrive(page, web_base_url, answer_extra, scope_extra, expected):
    a = {**_answer(None), **answer_extra}
    a["scope"] = {**_SCOPE, "source": "explicit", "scope_paths": [], **scope_extra}
    held: dict = {}
    install_api_mocks(page, settings=_CODEX)
    _route_conv(page, 9002, [a])
    page.route("**/world-options", lambda route: held.setdefault("route", route))
    page.goto(f"{web_base_url}/chat.html?conv=9002")
    expect(page.locator("#conv-title")).to_have_text("種類の会話")
    deadline = time.monotonic() + 5
    while "route" not in held:
        assert time.monotonic() < deadline, "/world-options が届かなかった"
        page.wait_for_timeout(20)
    # 復元が先に走ったので、調べ方は既定のまま
    held["route"].fallback()
    expect(page.locator("#version")).to_have_value("w1")
    expect(page.locator(f"#lens-seg [data-lens='{expected}']")).to_have_class(ON)
    assert _on_lens(page) == [expected]


def test_new_conversation_returns_to_investigate(page, web_base_url):
    a = _answer("investigate", how={"mode": "author"})
    _open(page, web_base_url, "/chat.html?conv=9004", setup=lambda: _route_conv(page, 9004, [a]))
    expect(page.locator("#lens-seg [data-lens='author']")).to_have_class(ON)
    page.locator("#newbtn").click()
    expect(page.locator("#lens-seg [data-lens='investigate']")).to_have_class(ON)
    assert _on_lens(page) == ["investigate"]


def test_restore_from_other_world_keeps_investigate(page, web_base_url):
    a = _answer("investigate", how={"mode": "author"})
    a["scope"] = {**_SCOPE, "world": "w9"}
    _open(page, web_base_url, "/chat.html?conv=9005", setup=lambda: _route_conv(page, 9005, [a]))
    expect(page.locator("#conv-title")).to_have_text("種類の会話")
    expect(page.locator("#version")).to_have_value("w1")
    expect(page.locator("#lens-seg [data-lens='investigate']")).to_have_class(ON)
    assert _on_lens(page) == ["investigate"]


# ===== 確認カードの送り直し =====

def _confirm_question(extra):
    return {
        "type": "question", "conversation_id": 101, "interaction_id": "confirm-abcd", "mode": "single",
        "prompt": "確認してから進めるよう指定されています。何を確認してから進めますか？",
        "options": [{"id": "scope", "label": "対象範囲（どの資料/システムか）",
                     "description": "どのフォルダ・資料・システムを対象にするか"}],
        "allow_free_text": True, "layer": None, "scope_paths": [], **extra,
    }


def _confirm_first_resend(page, base, question, text):
    calls = {"n": 0}
    answer_events = [{"type": "answer", "conversation_id": 101,
                      "message": {"answer": _answer("qa")}}]

    def handle_turn_stream(route):
        calls["n"] += 1
        events = [question] if calls["n"] == 1 else answer_events
        route.fulfill(status=200, headers=SSE, body=_sse_body(events))

    records = install_api_mocks(page, settings=_CODEX)
    page.route("**/chat/turns/*/stream?**", handle_turn_stream)
    page.goto(f"{base}/chat.html")
    _send(page, text)
    expect(page.locator(".askcard")).to_be_visible()
    page.locator("[data-qopt]").first.check()
    page.locator("[data-ask-submit]").click()
    expect(page.locator("#rt")).to_contain_text("完了")
    assert len(records["turn_starts"]) == 2
    return records["turn_starts"][1]


@pytest.mark.parametrize("extra, text, lens, prefix", [
    ({"lens": "impact", "lens_source": "explicit", "lens_block": None}, "確認してから進めて。", "investigate", None),
    ({"lens": "author", "lens_source": "explicit", "lens_block": None}, "確認してから進めて。", "author", None),
    ({"lens": "qa", "lens_source": "explicit", "lens_block": None}, "確認してから進めて。", "investigate", None),
    ({"lens": "impact", "lens_source": "slash", "lens_block": "qa"}, "/影響 確認してから進めて。", "investigate", "/影響 "),
    ({"lens": "author", "lens_source": "slash", "lens_block": "author"}, "/作成 確認してから進めて。", "author", "/作成 "),
])
def test_confirm_first_resend_lens(page, web_base_url, extra, text, lens, prefix):
    question = _confirm_question({"original_message": "確認してから進めて。", **extra})
    resend = _confirm_first_resend(page, web_base_url, question, text)
    assert resend["lens"] == lens
    if prefix:
        assert resend["message"].startswith(prefix)
    else:
        assert not resend["message"].startswith("/")
    expect(page.locator("#lens-seg [data-lens='investigate']")).to_have_class(ON)


# ===== 回答のチップ =====

def test_answer_lens_chips(page, web_base_url):
    answers = [
        _answer("impact"),
        _answer("qa"),
        _answer("troubleshoot"),
        _answer("author"),
        _answer("investigate"),
        _answer("investigate", how={"mode": "author"}),
        _answer("investigate", how={"mode": "investigate"}),
        _answer("investigate", how={"mode": "investigate", "doc_focus": True}),
        _answer("author", how={"mode": "author", "doc_focus": True}),
        _answer("xyz"),
        _answer("chat", scope={"source": "none"}),
    ]
    _open(page, web_base_url, "/chat.html?conv=9003", setup=lambda: _route_conv(page, 9003, answers))
    expect(page.locator("#conv-title")).to_have_text("種類の会話")
    cards = page.locator("#messages .msg:not(.user)")
    expect(cards).to_have_count(len(answers))
    first_chips = [cards.nth(i).locator(".chips .chip").first.text_content() for i in range(len(answers))]
    assert first_chips == [
        "影響範囲分析", "仕様問い合わせ", "トラブルシュート", "資料を作成", "調べる",
        "作る", "調べる", "資料中心の指定で調べました", "作る",
        "xyz", "💬 共有資料は見ていません",
    ]
    # 調べ方の注記がある回答は、種類のチップを重ねて出さない
    for i in (5, 6, 7, 8):
        assert cards.nth(i).locator(".chips .chip").all_text_contents().count("資料を作成") == 0
        assert cards.nth(i).locator(".chips .chip").all_text_contents().count("影響範囲分析") == 0
    assert cards.nth(5).locator(".chips .chip").all_text_contents().count("調べる") == 0


# ===== 書き出し =====

def test_export_first_lines_per_kind(page, web_base_url, tmp_path):
    answers = [
        _answer("impact"), _answer("qa"), _answer("troubleshoot"), _answer("author"), _answer("investigate"),
        _answer("chat"), _answer("clarify"), _answer("xyz"), _answer(None),
        _answer("investigate", how={"mode": "author"}),
        _answer("investigate", how={"mode": "investigate"}),
        _answer("investigate", how={"mode": "investigate", "doc_focus": True}),
        _answer("author", how={"mode": "author", "doc_focus": True}),
    ]
    _open(page, web_base_url)
    msgs = []
    for a in answers:
        msgs.append({"role": "user", "content": "質問です"})
        msgs.append({"role": "assistant", "answer": a})
    with page.expect_download() as dl_info:
        page.evaluate(
            "async (msgs) => { const m = await import('/chat/menus.js'); m.exportMessages('t', msgs, 'txt'); }",
            msgs)
    out = tmp_path / "export.txt"
    dl_info.value.save_as(out)
    lines = out.read_text(encoding="utf-8").splitlines()
    assert [ln for ln in lines if ln.startswith("回答（")] == [
        "回答（影響範囲分析）", "回答（仕様問い合わせ）", "回答（トラブルシュート）", "回答（資料を作成）", "回答（調べる）",
        "回答（通常チャット）", "回答（clarify）", "回答（xyz）", "回答（未判定）",
        "回答（調べる）", "回答（調べる）", "回答（調べる）", "回答（資料を作成）",
    ]
    assert [ln for ln in lines if ln.startswith("調べ方: ")] == [
        "調べ方: 作る", "調べ方: 調べる", "調べ方: 資料中心の指定で調べました", "調べ方: 作る",
    ]
