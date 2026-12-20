from __future__ import annotations

import pytest
from _chat_page import _answer_events, _ask, _open, _open_conv, _send, expect
from mock_api import IMPACT_ANSWER


def test_chat_answer_renders_markdown_after_stream_completes(page, web_base_url):
    md_answer = {**IMPACT_ANSWER, "headline": "**結論**: `list_docs` で確認した結果、**6件**でした。"}
    _open(page, web_base_url, stream_events=_answer_events(md_answer))
    _ask(page, "4期更改資料はどのくらいある？")

    headline = page.locator(".headline").last
    expect(headline.locator("strong")).to_have_count(2)
    expect(headline.locator("code")).to_have_count(1)
    expect(headline).to_contain_text("list_docs")
    expect(headline).not_to_contain_text("**")


def test_long_answer_wraps_text_and_scrolls_only_table_and_code(page, web_base_url):
    path = "sample/" + "long_filename" * 20 + ".txt"
    body = (
        f"## 調査結果\n\n原本は {path}\n\n1. 参照先\n   - `{path}`\n\n"
        "| 項目 | 条件 | 件数 | 出典 | 判定 | 備考 |\n|---|---|---|---|---|---|\n"
        f"| 対象 | 例外 | 12 | {path} | 保留 | 要確認 |\n\n"
        + "```\n" + "SELECT field, " * 40 + "last_field\n```"
    )
    _open(page, web_base_url, stream_events=_answer_events({"lens": "chat", "body": body}))
    _ask(page, "調査結果を表示して")
    headline = page.locator(".headline").last
    expect(headline.locator("ol ul code")).to_have_text(path)
    page.set_viewport_size({"width": 360, "height": 800})
    page.locator("#messages").evaluate("el => el.style.fontSize = '24px'")
    page.wait_for_selector(".app.lzero.rzero")
    assert headline.evaluate("el => el.scrollWidth <= el.clientWidth")
    for selector in ("table", "pre"):
        assert headline.locator(selector).evaluate("el => el.scrollWidth > el.clientWidth")


def test_chat_copy_button_preserves_raw_markdown_not_rendered_html(page, web_base_url):
    try:
        page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    except Exception:
        pytest.skip("このブラウザ/環境ではクリップボード権限を付与できない")
    _open(page, web_base_url)
    _open_conv(page, 105)

    page.locator(".headline").last.locator("xpath=ancestor::div[contains(@class,'a-body')]")\
        .locator("[data-copy]").click()
    expect(page.locator("#toast")).to_contain_text("コピーしました")
    copied = page.evaluate("navigator.clipboard.readText()")
    assert "**結論**" in copied and "`list_docs`" in copied and "**6件**" in copied, copied


_TIMEOUT_NOTICE = "（時間の上限に達したため、ここまでの結果で打ち切りました）"


def _resume_answer(flag):
    answer = {
        "lens": "qa", "headline": "次に資料を確認します。",
        "route": {"path": ["文書を検索"]}, "summary": {"total": 0},
        "scope": {"world": "w1", "scope_paths": [], "source": "explicit", "layer": "both", "layer_applied": True},
        "data": {"citations": ["doc1"]}, "sources": ["doc1"],
        "retry_hints": [{"kind": "resume", "label": "続きを調べる", "action": {"message": "続きを調べて"}}],
    }
    text = {"notices": _TIMEOUT_NOTICE, "ingest_incomplete": "この資料フォルダは取り込みが途中で止まっているため、検索の一部が古い内容のままの可能性があります。"}.get(flag) or "AI が途中経過を伝えたまま調査を終えたため、途中までの結果です。「続きを調べる」を押すと続きから調べられます。"
    answer.update(body="次に資料を確認します。", completion="partial", answer_schema=2,
                  notices=[{"kind": "wall_clock" if flag == "notices" else flag, "text": text}],
                  headline=text + "\n\n次に資料を確認します。")
    if flag == "stopped_early":
        answer["codex_stopped_early"] = True
    return answer


@pytest.mark.parametrize("flag, note_selector, note_text", [
    ("notices", ".answer-notice", "時間の上限に達したため"),
    ("stopped_early", ".answer-notice", "AI が途中経過を伝えたまま調査を終えたため、途中までの結果です"),
    ("ingest_incomplete", ".answer-notice", "取り込みが途中で止まっている"),
])
def test_codex_incomplete_note_and_continue_button_resends_fixed_message(
        page, web_base_url, flag, note_selector, note_text):
    records = _open(page, web_base_url, stream_events=_answer_events(_resume_answer(flag)))
    _send(page, "消費税率とは？")
    expect(page.locator("#messages")).to_contain_text("次に資料を確認します。")
    note = page.locator(note_selector).last
    expect(note).to_be_visible()
    expect(note).to_contain_text(note_text)
    if True:
        # 注記は本文の上の別要素で、本文の欄には混ざらない。
        expect(page.locator(".a-body > .answer-notices + .headline")).to_have_count(1)
        expect(page.locator(".headline").last).not_to_contain_text("時間の上限")

    page.locator(".retry-hint-btn", has_text="続きを調べる").click()
    expect(page.locator("#rt")).to_contain_text("途中までの回答")
    body = records["turn_starts"][-1]
    assert body.get("message") == "続きを調べて"
    assert not body.get("scope_paths")
    assert body.get("layer") is None


@pytest.mark.parametrize("answer, expect_notice", [
    ({"lens": "qa", "headline": "旧形式の回答です。", "sources": [], "summary": {"total": 0}}, False),
    ({"lens": "qa", "headline": "注記の文。\n\n新形式の回答です。", "body": "新形式の回答です。", "answer_schema": 2,
      "completion": "partial", "notices": [{"kind": "stopped", "text": "注記の文。"}],
      "sources": [], "summary": {"total": 0}}, True),
])
def test_old_and_new_rows_render_and_export_with_notices(page, web_base_url, tmp_path, answer, expect_notice):
    _open(page, web_base_url, stream_events=_answer_events(answer, conv=120))
    _send(page, "質問です")
    expect(page.locator("#messages")).to_contain_text("回答です。")
    assert page.locator(".answer-notice").count() == (1 if expect_notice else 0)
    # 書き出し（メニューの実装 exportMessages）へ保存行と同じ形を渡す。
    with page.expect_download() as dl_info:
        page.evaluate(
            "async (msgs) => { const m = await import('/chat/menus.js'); m.exportMessages('t', msgs, 'txt'); }",
            [{"role": "user", "content": "質問です"}, {"role": "assistant", "answer": answer}])
    txt_path = tmp_path / "export.txt"
    dl_info.value.save_as(txt_path)
    txt = txt_path.read_text(encoding="utf-8")
    assert answer.get("body", answer["headline"]) in txt
    assert ("※ 注記の文。" in txt and "途中までの回答" in txt) == expect_notice
    assert txt.count("旧形式の回答です。" if not expect_notice else "注記の文。") == 1


def _md(page, web_base_url, text):
    page.goto(f"{web_base_url}/login.html")
    return page.evaluate("(t) => Sherpa.mdLite(t)", text)


_MDLITE_EXACT = [
    ("* 一\n  - 一の子\n  1. 番号の子\n+ 二",
     "<ul><li>一<ul><li>一の子</li></ul><ol><li>番号の子</li></ol></li><li>二</li></ul>"),
    ("> 引用 **強調**\n> 続き\n\n---\n\n#### 見出し4",
     "<blockquote><p>引用 <strong>強調</strong><br>続き</p></blockquote><hr><p><strong>見出し4</strong></p>"),
    ("SELECT * FROM T WHERE a * b > 0", "<p>SELECT * FROM T WHERE a * b &gt; 0</p>"),
    ("*.cbl と *.cpy を対象", "<p>*.cbl と *.cpy を対象</p>"),
    ("| 条件 | 意味 |\n|---|---|\n| A \\| B | A または B |",
     "<table class=\"md-table\"><thead><tr><th>条件</th><th>意味</th></tr></thead>"
     "<tbody><tr><td>A | B</td><td>A または B</td></tr></tbody></table>"),
    ("| コード | 意味 |\n|---|---|\n| `a|b` | aまたはb |",
     "<table class=\"md-table\"><thead><tr><th>コード</th><th>意味</th></tr></thead>"
     "<tbody><tr><td><code>a|b</code></td><td>aまたはb</td></tr></tbody></table>"),
    ("残高 >= 0 の場合\n>= 0 なら継続", "<p>残高 &gt;= 0 の場合<br>&gt;= 0 なら継続</p>"),
    ("``` sql\nSELECT 1\n```\n\n次の段落 **太字**",
     '<pre class="md-code"><code>SELECT 1</code></pre><p>次の段落 <strong>太字</strong></p>'),
    ("1. 実行:\n   ```sql\n   SELECT 1\n   ```\n2. 完了",
     '<ol><li>実行:<pre class="md-code"><code>SELECT 1</code></pre></li><li>完了</li></ol>'),
    ("1. 手順A\n\n2. 手順B\n\n3. 手順C", "<ol><li>手順A</li><li>手順B</li><li>手順C</li></ol>"),
    ("1. 手順A\n   詳細A\n2. 手順B", "<ol><li>手順A<br>詳細A</li><li>手順B</li></ol>"),
    ("3. 三\n4. 四", '<ol start="3"><li>三</li><li>四</li></ol>'),
    ("[wiki](https://ja.wikipedia.org/wiki/COBOL_(言語)) を参照",
     '<p><a href="https://ja.wikipedia.org/wiki/COBOL_(言語)" '
     'target="_blank" rel="noopener noreferrer">wiki</a> を参照</p>'),
    ("| a | b |\n|---|---|\n| 1 | 2\n| 3 | 4 |",
     "<table class=\"md-table\"><thead><tr><th>a</th><th>b</th></tr></thead>"
     "<tbody><tr><td>1</td><td>2</td></tr><tr><td>3</td><td>4</td></tr></tbody></table>"),
    ("項目 | 件数\n--- | ---\nA | 1",
     "<table class=\"md-table\"><thead><tr><th>項目</th><th>件数</th></tr></thead>"
     "<tbody><tr><td>A</td><td>1</td></tr></tbody></table>"),
    ("**`MOVE`** 文は転記", "<p><strong><code>MOVE</code></strong> 文は転記</p>"),
    ("**COUNT(*)** は **NULL** を数えない", "<p><strong>COUNT(*)</strong> は <strong>NULL</strong> を数えない</p>"),
    ("[`README.md`](https://x/README.md)",
     '<p><a href="https://x/README.md" target="_blank" '
     'rel="noopener noreferrer"><code>README.md</code></a></p>'),
    ("**COUNT(*)** と **COUNT(*)**", "<p><strong>COUNT(*)</strong> と <strong>COUNT(*)</strong></p>"),
    ("1. 実行:\n   ```\n   cmd\n   ```\n   出力を確認する\n2. 次へ",
     '<ol><li>実行:<pre class="md-code"><code>cmd</code></pre><div>出力を確認する</div></li>'
     '<li>次へ</li></ol>'),
    ("````\n```\nx\n```\n````", '<pre class="md-code"><code>```\nx\n```</code></pre>'),
    ("- a\n", "<ul><li>a</li></ul>"),
    ("テキスト\n- a\n- b\n", "<p>テキスト</p><ul><li>a</li><li>b</li></ul>"),
    ("- 項目\n\n  > 引用文", "<ul><li>項目</li></ul><blockquote><p>引用文</p></blockquote>"),
    ("1. 親\n   1. 子\n      ```\n      SELECT 1\n      ```",
     '<ol><li>親<ol><li>子<pre class="md-code"><code>SELECT 1</code></pre></li></ol></li></ol>'),
]


def test_mdlite_renders_expected_html(page, web_base_url):
    page.goto(f"{web_base_url}/login.html")
    for text, expected in _MDLITE_EXACT:
        html = page.evaluate("(t) => Sherpa.mdLite(t)", text)
        assert html == expected, text


def test_mdlite_tables_links_and_escaping(page, web_base_url):
    html = _md(page, web_base_url, "| 項目 | 件数 |\n|---|--:|\n| A | 1 |\n| B | 2 |")
    assert html.startswith('<table class="md-table"><thead><tr><th>項目</th><th class="md-al-right">件数</th></tr></thead>')
    assert '<tr><td>B</td><td class="md-al-right">2</td></tr>' in html

    html = _md(page, web_base_url,
               "[資料](https://example.com/a?x=1&y=2) [危険](javascript:alert(1)) [d](data:text/html,x)")
    assert '<a href="https://example.com/a?x=1&amp;y=2" target="_blank" rel="noopener noreferrer">資料</a>' in html
    assert "<a" in html and html.count("<a ") == 1
    assert "[危険](javascript:alert(1))" in html

    html = _md(page, web_base_url, "| <b>x</b> |\n|---|\n| <img src=x onerror=window.__xss=1> |\n\n> <script>1</script>")
    assert "<b>" not in html and "<img" not in html and "<script>" not in html
    assert "&lt;img src=x onerror=window.__xss=1&gt;" in html

    html = _md(page, web_base_url, "| a | b |\n|---|---|\n| 1 | 2 |\n| `x | 3 |\n| 4 | 5 |")
    assert html.count("<tr>") == 4
    assert "<td>`x</td><td>3</td>" in html

    html = _md(page, web_base_url, "| a | b |\n|---|---|\n| 1 | 2 | 3 |\n| 4 | 5 |")
    assert "<td>2 | 3</td>" in html
    assert "<td>4</td><td>5</td>" in html
    assert "<p>" not in html

    html = _md(page, web_base_url, "1. 手順\n\n   | A | B |\n   |---|---|\n   | 1 | 2 |")
    assert html.startswith("<ol><li>手順</li></ol><table")
