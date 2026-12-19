#!/usr/bin/env python3
"""回答の種類の定義（`sherpa/answer_kinds.py`）から、画面が読む `web/answer-kinds.js` と `web/chat.html` のボタンを書き出す。

    scripts/dev/gen_answer_kinds_web.py            # 書き出す
    scripts/dev/gen_answer_kinds_web.py --check    # 書き出したものが定義と同じか確かめる（違えば終了コード 1）

試験: tests/unit/test_answer_kinds_web.py
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sherpa import answer_kinds as ak  # noqa: E402

JS_PATH = ROOT / "web" / "answer-kinds.js"
HTML_PATH = ROOT / "web" / "chat.html"
BEGIN = "<!-- answer-kinds buttons: 書き出したもの（直すのは sherpa/answer_kinds.py） -->"
END = "<!-- /answer-kinds buttons -->"
_BLOCK_RE = re.compile(r"(?P<indent>[ \t]*)" + re.escape(BEGIN) + r".*?" + re.escape(END), re.S)


def _js_value(v) -> str:
    """値を凍結した JS の値の文字列にする。"""
    if isinstance(v, dict):
        return "Object.freeze({ " + ", ".join(f"{json.dumps(k, ensure_ascii=False)}: {json.dumps(x, ensure_ascii=False)}" for k, x in v.items()) + " })"
    return "Object.freeze([" + ", ".join(json.dumps(x, ensure_ascii=False) for x in v) + "])"


def render_js() -> str:
    """`web/answer-kinds.js` の中身。"""
    fields = [
        ("buttons", ak.names("button")),
        ("docFocus", ak.names("doc_focus_option")),
        ("labels", ak.table("label")),
        ("answerLabels", ak.table("answer_label")),
        ("statsOrder", ak.STATS_ORDER),
        ("statsColors", ak.table("stats_color", ak.STATS_ORDER)),
    ]
    body = "".join(f"  {name}: {_js_value(v)},\n" for name, v in fields)
    return ("// 回答の種類の一覧と表示名。scripts/dev/gen_answer_kinds_web.py が書き出したもの。手で直さない（直すのは sherpa/answer_kinds.py）。\n"
            "'use strict';\n\n"
            "window.AnswerKinds = Object.freeze({\n" + body + "});\n")


def render_buttons(indent: str) -> str:
    """`web/chat.html` の印のあいだ（印を含む）。先頭のボタンを初めの選択にする。"""
    labels = ak.table("label")
    rows = [f'{indent}<button class="segbtn{" on" if i == 0 else ""}" data-lens="{n}" type="button">{labels[n]}</button>'
            for i, n in enumerate(ak.names("button"))]
    return "\n".join([indent + BEGIN, *rows, indent + END])


def render_html(text: str) -> str:
    """`web/chat.html` の印のあいだを書き換えた全文。印が 1 組でなければ止める。"""
    found = list(_BLOCK_RE.finditer(text))
    if len(found) != 1:
        raise SystemExit(f"{HTML_PATH.relative_to(ROOT)} に印が 1 組ありません（{len(found)} 組）")
    m = found[0]
    return text[:m.start()] + render_buttons(m.group("indent")) + text[m.end():]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="書き出したものが定義と同じか確かめる")
    args = ap.parse_args(argv)
    html = HTML_PATH.read_text(encoding="utf-8")
    want = {JS_PATH: render_js(), HTML_PATH: render_html(html)}
    stale = [p for p, text in want.items() if not p.exists() or p.read_text(encoding="utf-8") != text]
    if args.check:
        for p in stale:
            print(f"定義と違います: {p.relative_to(ROOT)}（scripts/dev/gen_answer_kinds_web.py を走らせる）")
        return 1 if stale else 0
    for p in stale:
        p.write_text(want[p], encoding="utf-8")
        print(f"書き出しました: {p.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
