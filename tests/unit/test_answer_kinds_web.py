"""回答の種類の定義から書き出した画面のファイル（`web/answer-kinds.js`・`web/chat.html` のボタン）が定義と同じで、今の値のままであること。

期待値は文字どおり書き写した値。
"""
from __future__ import annotations

import importlib.util
import pathlib

import pytest

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _tool():
    spec = importlib.util.spec_from_file_location("gen_answer_kinds_web", ROOT / "scripts" / "dev/gen_answer_kinds_web.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_JS = (
    "// 回答の種類の一覧と表示名。scripts/dev/gen_answer_kinds_web.py が書き出したもの。手で直さない（直すのは sherpa/answer_kinds.py）。\n"
    "'use strict';\n"
    "\n"
    "window.AnswerKinds = Object.freeze({\n"
    '  buttons: Object.freeze(["investigate", "author"]),\n'
    '  docFocus: Object.freeze(["investigate"]),\n'
    '  labels: Object.freeze({ "investigate": "調べる", "impact": "影響分析", "troubleshoot": "トラブルシュート",'
    ' "qa": "仕様問い合わせ", "author": "作る", "chat": "素の会話" }),\n'
    '  answerLabels: Object.freeze({ "investigate": "調べる", "impact": "影響範囲分析", "troubleshoot": "トラブルシュート",'
    ' "qa": "仕様問い合わせ", "author": "資料を作成", "chat": "通常チャット" }),\n'
    '  statsOrder: Object.freeze(["investigate", "author", "impact", "qa", "troubleshoot", "chat"]),\n'
    '  statsColors: Object.freeze({ "investigate": "var(--accent)", "author": "var(--ok)", "impact": "var(--accent)",'
    ' "qa": "var(--ok)", "troubleshoot": "var(--warn)", "chat": "var(--ink-3)" }),\n'
    "});\n"
)
_BUTTONS = (
    "            <!-- answer-kinds buttons: 書き出したもの（直すのは sherpa/answer_kinds.py） -->\n"
    '            <button class="segbtn on" data-lens="investigate" type="button">調べる</button>\n'
    '            <button class="segbtn" data-lens="author" type="button">作る</button>\n'
    "            <!-- /answer-kinds buttons -->"
)


def test_written_js_matches_definition_and_pinned_text():
    tool = _tool()
    assert tool.render_js() == _JS
    assert (ROOT / "web" / "answer-kinds.js").read_text(encoding="utf-8") == _JS


def test_chat_html_buttons_match_definition_and_pinned_text():
    tool = _tool()
    html = (ROOT / "web" / "chat.html").read_text(encoding="utf-8")
    assert tool.render_html(html) == html
    assert html.count(_BUTTONS) == 1
    assert '<div class="seg" id="lens-seg">\n' + _BUTTONS + "\n          </div>" in html


def test_check_mode_passes(capsys):
    assert _tool().main(["--check"]) == 0
    assert capsys.readouterr().out == ""


def test_render_html_rejects_missing_or_doubled_markers():
    tool = _tool()
    html = (ROOT / "web" / "chat.html").read_text(encoding="utf-8")
    with pytest.raises(SystemExit):
        tool.render_html(html.replace(tool.BEGIN, ""))
    with pytest.raises(SystemExit):
        tool.render_html(html + _BUTTONS)
