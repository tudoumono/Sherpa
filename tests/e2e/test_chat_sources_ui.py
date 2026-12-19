from __future__ import annotations

import re

from _chat_page import DOC, _answer_events, _open, _open_conv, _send, expect

_AUTHOR_ANSWER = {
    "lens": "author",
    "headline": "消費税率の一覧をExcelにまとめました。",
    "route": {"path": ["文書を検索", "資料を作成"]},
    "summary": {"total": 1},
    "scope": {"world": "w1", "scope_paths": [], "source": "all"},
    "data": {"citations": [{"doc_id": DOC, "quote": "消費税率は10%", "span": [3, 3]}]},
    "sources": [{"doc_id": DOC, "download_url": "/documents/download?world=w1&rel=x"}],
    "created_files": [{"name": "消費税率一覧.xlsx", "download_url": "/workspace/files/501/download"}],
}


def test_created_files_card_displays_with_working_download_link(page, web_base_url):
    records = _open(page, web_base_url, stream_events=[
        {"type": "node", "id": "codex", "kind": "think", "status": "done",
         "label": "Codex が調べる", "detail": "調べて回答をまとめました"},
        *_answer_events(_AUTHOR_ANSWER),
    ])
    _send(page, "消費税率の一覧をExcelにまとめて")

    expect(page.locator("#messages")).to_contain_text("資料を作成")
    expect(page.locator("#messages")).to_contain_text("作成したファイル")
    link = page.locator(".created-files a[data-dl]").first
    expect(link).to_have_text("消費税率一覧.xlsx")
    assert link.get_attribute("href") == "/workspace/files/501/download"
    expect(page.locator(".created-files-link")).to_have_text("マイワークスペースで開く")

    with page.expect_download() as dl_info:
        link.click()
    assert dl_info.value.suggested_filename == "消費税率一覧.xlsx", \
        f"保存名がカードのファイル名と一致しない: {dl_info.value.suggested_filename}"
    assert records["workspace_downloads"] == ["/workspace/files/501/download"], \
        "/workspace/files/{id}/download が呼ばれていない"

    _open_conv(page, 106)
    expect(page.locator("#messages")).to_contain_text("作成したファイル")
    history_link = page.locator(".created-files a[data-dl]").last
    expect(history_link).to_have_text("消費税率一覧.xlsx")
    assert history_link.get_attribute("href") == "/workspace/files/501/download"


def test_chat_qa_citations_show_locations_without_quotes_and_toggle(page, web_base_url):
    qa_answer = {
        "lens": "qa", "headline": "端数処理は切り捨てです。",
        "route": {"path": ["資料"]},
        "summary": {"total": 2},
        "data": {"citations": [
            {"doc_id": DOC, "span": [10, 12], "quote": "端数は切り捨てとする。"},
            {"doc_id": DOC, "span": [20, 21], "quote": "1円未満切り捨て。"},
        ]},
        "sources": [{"doc_id": DOC, "download_url": "/documents/download?world=w1&rel=x"}],
    }
    _open(page, web_base_url, stream_events=_answer_events(qa_answer))
    _send(page, "端数処理は？")

    group = page.locator(".ref-extra details")
    expect(group.locator("summary")).to_contain_text("回答の根拠")
    expect(group.locator(".ref-path")).to_have_text(DOC)
    expect(group.locator(".ref-location")).to_have_text("行10-12、行20-21")
    for c in qa_answer["data"]["citations"]:
        expect(page.locator("#messages")).not_to_contain_text(c["quote"])
    group.locator("summary").click()
    expect(group.locator(".ref-entry")).to_be_hidden()
    group.locator("summary").click()
    expect(group.locator(".ref-entry")).to_be_visible()


_EV0_ANSWER = {
    "lens": "qa",
    "headline": "確認しました。",
    "route": {"path": ["文書を検索"]},
    "summary": {"total": 1},
    "scope": {"world": "w1", "scope_paths": [], "source": "all"},
    "data": {"citations": [{"doc_id": DOC, "quote": "消費税率は10%", "span": [3, 3]}]},
    "sources": [
        {"doc_id": DOC, "download_url": "/documents/download?world=w1&rel=x"},
        {"doc_id": "<script>alert(1)</script>.md", "download_url": "/documents/download?world=w1&rel=y"},
        {"doc_id": "参考資料.md", "download_url": "/documents/download?world=w1&rel=z"},
    ],
    "sources_verified": [DOC],
}


def test_chat_sources_split_grounded_and_reference_and_export_follows(page, web_base_url, tmp_path):
    _open(page, web_base_url, stream_events=_answer_events(_EV0_ANSWER, conv=110))
    _send(page, "消費税率は?")

    refs = page.locator(".ref-list")
    expect(refs.locator(".ref-extra details .ref-path")).to_have_text(DOC)
    expect(refs.locator(".ref-unknown .ref-path")).to_have_text(["<script>alert(1)</script>.md", "参考資料.md"])
    assert "<script>alert(1)</script>" not in refs.inner_html(), "doc_id がエスケープされず生の script タグとして描画されている"
    assert "&lt;script&gt;" in refs.inner_html()

    page.locator("#exportbtn").click()
    with page.expect_download() as dl_info:
        page.locator('.save-chat select').select_option('txt')
        page.locator('.save-chat .btn-primary').click()
    txt_path = tmp_path / "export.txt"
    dl_info.value.save_as(txt_path)
    txt = txt_path.read_text(encoding="utf-8")
    assert "根拠: 4期/02_設計/01_基本設計/税計算仕様書.md" in txt
    assert "参考: 参考資料.md" in txt
    assert "出典: " not in txt

    page.locator("#exportbtn").click()
    with page.expect_download() as dl_info:
        page.locator('.save-chat select').select_option('md')
        page.locator('.save-chat .btn-primary').click()
    md_path = tmp_path / "export.md"
    dl_info.value.save_as(md_path)
    md = md_path.read_text(encoding="utf-8")
    assert "**根拠:** 4期/02_設計/01_基本設計/税計算仕様書.md" in md
    assert "**参考:** 参考資料.md" in md


_STAMP = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} 更新")  # 表示は端末の時刻帯へ変換されるため日付は固定しない
_PROV_ANSWER = {
    "lens": "qa",
    "headline": "確認しました。",
    "route": {"path": ["文書を検索"]},
    "summary": {"total": 2},
    "scope": {"world": "w1", "scope_paths": [], "source": "all"},
    "data": {"citations": [
        {"doc_id": DOC, "quote": "消費税率は10%", "span": [3, 3], "generation": "4期", "modified_at": "2026-07-01T03:04:05Z"},
        {"doc_id": "直下メモ.md", "quote": "直下の本文", "span": [1, 1], "modified_at": "2026-07-01T03:04:05Z"},
    ]},
    "sources": [
        {"doc_id": DOC, "download_url": "/documents/download?world=w1&rel=x", "generation": "4期", "modified_at": "2026-07-01T03:04:05Z"},
        {"doc_id": "直下メモ.md", "download_url": "/documents/download?world=w1&rel=y", "modified_at": "2026-07-01T03:04:05Z"},
        {"doc_id": "古い仕様.md", "download_url": "/documents/download?world=w1&rel=z"},
    ],
}


def test_chat_sources_show_generation_and_modified_at_per_document(page, web_base_url):
    _open(page, web_base_url, stream_events=_answer_events(_PROV_ANSWER, conv=111))
    _send(page, "消費税率は?")

    sources = page.locator(".ref-list")
    expect(sources).to_contain_text("税計算仕様書.md")
    rows = sources.locator(".cite-prov")
    expect(rows).to_have_count(2)  # 古い仕様.md は世代も時点も無いので何も添えない
    first, second = rows.nth(0).inner_text(), rows.nth(1).inner_text()
    assert first.startswith("（4期・") and _STAMP.search(first), first
    assert "4期" not in second and _STAMP.search(second), second  # 資料フォルダ直下の資料は世代を出さず時点だけ
    expect(sources.locator("a[data-dl]")).to_have_count(3)  # 既存のリンクは変わらない
    expect(sources.get_by_role("link", name="税計算仕様書.md の原本をダウンロード")).to_have_attribute("href", "/documents/download?world=w1&rel=x")


def test_chat_cites_card_shows_generation_and_modified_at(page, web_base_url):
    _open(page, web_base_url, stream_events=_answer_events(_PROV_ANSWER, conv=112))
    _send(page, "消費税率は?")

    cites = page.locator(".ref-extra details .ref-entry")
    expect(cites).to_have_count(2)
    expect(cites.locator(".ref-location")).to_have_text(["行3", "行1"])
    assert cites.nth(0).locator(".cite-prov").inner_text().startswith("（4期・")
    assert "4期" not in cites.nth(1).locator(".cite-prov").inner_text()
    expect(page.locator("#messages")).not_to_contain_text("消費税率は10%")


def test_chat_referenced_docs_show_generation_and_modified_at(page, web_base_url):
    answer = {**_PROV_ANSWER, "referenced_docs": [
        {"path": DOC, "ranges": [[3, 5]], "unopened": False},
        {"path": "直下メモ.md", "ranges": [], "unopened": False},
        {"path": "古い仕様.md", "ranges": [], "unopened": False}]}
    _open(page, web_base_url, stream_events=_answer_events(answer, conv=113))
    _send(page, "消費税率は?")

    block = page.locator(".ref-list")
    expect(block.locator("a[data-dl]")).to_have_count(3)
    expect(block.locator(".cite-prov")).to_have_count(2)
    assert block.locator(".cite-prov").nth(0).inner_text().startswith("（4期・")
    assert "4期" not in block.locator(".cite-prov").nth(1).inner_text()
    expect(block.locator(".ref-entry", has_text=DOC).locator(".ref-location")).to_contain_text("行3-5")


def test_chat_body_doc_names_become_links_and_mentioned_only_docs_are_marked(page, web_base_url):
    answer = {**_PROV_ANSWER, "headline": f"{DOC} に書かれています。`古い仕様.md` も見ました。",
              "body": f"{DOC} に書かれています。`古い仕様.md` も見ました。",
              "referenced_docs": [
                  {"path": DOC, "ranges": [[3, 5]], "unopened": False},
                  {"path": "古い仕様.md", "ranges": [], "unopened": False, "mentioned_only": True},
                  {"path": "直下メモ.md", "ranges": [[2, 4]], "unopened": False, "mentioned_only": True}]}
    _open(page, web_base_url, stream_events=_answer_events(answer, conv=114))
    _send(page, "消費税率は?")

    head = page.locator(".headline").last
    links = head.locator("a[data-dl]")
    expect(links).to_have_count(2)
    expect(links.nth(0)).to_have_text(DOC)
    assert links.nth(0).get_attribute("href") == "/documents/download?world=w1&rel=x"
    expect(links.nth(1)).to_have_text("古い仕様.md")
    block = page.locator(".ref-list")
    expect(block.locator(".ref-unknown .ref-path")).to_have_text("古い仕様.md")
    expect(block.locator(".ref-unknown .ref-location")).to_have_count(0)
    expect(block.locator(".ref-entry", has_text="直下メモ.md").locator(".ref-location")).to_contain_text("行2-4")
    expect(block).not_to_contain_text("開いた記録なし")


def test_export_marks_mentioned_only_docs(page, web_base_url, tmp_path):
    answer = {**_PROV_ANSWER, "referenced_docs": [
        {"path": DOC, "ranges": [], "unopened": False},
        {"path": "古い仕様.md", "ranges": [], "unopened": False, "mentioned_only": True}]}
    _open(page, web_base_url, stream_events=_answer_events(answer, conv=121))
    with page.expect_download() as dl_info:
        page.evaluate(
            "async (msgs) => { const m = await import('/chat/menus.js'); m.exportMessages('t', msgs, 'txt'); }",
            [{"role": "user", "content": "質問です"}, {"role": "assistant", "answer": answer}])
    out = tmp_path / "export.txt"
    dl_info.value.save_as(out)
    lines = out.read_text(encoding="utf-8").splitlines()
    assert f"・{DOC}" in lines
    assert "・古い仕様.md（本文で名前が出た資料・読み取り機能で開いた記録なし）" in lines


_TROUBLE_DEGRADED_ANSWER = {
    "lens": "troubleshoot",
    "headline": "関係のつながりをたどる検索が使えないため、資料とソースを直接調べて回答します。\n\n夜間バッチの停止は TAXCALC の異常終了が原因の可能性があります。",
    "route": {"path": ["文書を検索"]}, "summary": {"total": 1},
    "scope": {"world": "w1", "scope_paths": [], "source": "all", "layer": "both"},
    "data": {"type": "qa", "citations": [
        {"doc_id": "4期/03_開発/01_ソース/TAXCALC.cbl", "span": [10, 12], "quote": "ABEND-CODE 0C7"}]},
    "sources": [],
}


def test_troubleshoot_without_candidates_falls_back_to_citation_view(page, web_base_url):
    _open(page, web_base_url, stream_events=_answer_events(_TROUBLE_DEGRADED_ANSWER))
    _send(page, "夜間バッチが止まる")
    expect(page.locator("#messages")).to_contain_text("資料とソースを直接調べて回答します")
    row = page.locator(".ref-extra details .ref-entry")
    expect(row.locator(".ref-path")).to_have_text("4期/03_開発/01_ソース/TAXCALC.cbl")
    expect(row.locator(".ref-location")).to_have_text("行10-12")
    expect(row).to_contain_text("この画面ではダウンロードできません")
    expect(page.locator("#messages")).not_to_contain_text("ABEND-CODE 0C7")


def test_export_includes_citations_when_troubleshoot_degraded_to_qa_shape(page, web_base_url, tmp_path):
    _open(page, web_base_url, "/chat.html?conv=119")
    expect(page.locator("#messages .ref-location")).to_have_text("行10-12")

    page.locator("#exportbtn").click()
    with page.expect_download() as dl_info:
        page.locator('.save-chat select').select_option('txt')
        page.locator('.save-chat .btn-primary').click()
    txt_path = tmp_path / "export_degraded.txt"
    dl_info.value.save_as(txt_path)
    assert "4期/03_開発/01_ソース/TAXCALC.cbl（行10-12）: ABEND-CODE 0C7" in txt_path.read_text(encoding="utf-8")


_MANY_CANDIDATES_ANSWER = {
    "lens": "troubleshoot", "headline": "原因候補です。", "body": "原因候補です。", "answer_schema": 2,
    "summary": {"total": 10},
    "data": {"candidates": [{"name": f"候補{i}", "role": "原因"} for i in range(10)]},
    "sources": [{"doc_id": "a/b.md", "download_url": "/documents/download?world=w&rel=a%2Fb.md"},
                {"doc_id": "c/d.md"}],
    "personal_sources": [{"doc_id": "個人メモ.txt", "quote": "あ" * 250}],
}


def test_trouble_candidates_show_more_count_unlinked_source_and_clipped_personal_quote(page, web_base_url):
    _open(page, web_base_url, stream_events=_answer_events(_MANY_CANDIDATES_ANSWER))
    _send(page, "夜間バッチが止まる")
    expect(page.locator(".cand")).to_have_count(10)   # 折りたたみの中も含めて全件ある
    more = page.locator("details.cand-more")
    expect(more.locator("summary")).to_contain_text("ほか 2 件")
    expect(more.locator(".cand")).to_have_count(2)
    # リンクの無い出典は href を空にせず、ダウンロードできないと分かる。
    refs = page.locator(".ref-unknown")
    refs.locator("summary").click()
    expect(refs.locator("a[data-dl]")).to_have_attribute("href", "/documents/download?world=w&rel=a%2Fb.md")
    expect(refs.locator(".ref-entry", has_text="c/d.md")).to_contain_text("この画面ではダウンロードできません")
    snippet = page.locator(".personal-sources .src-snippet").inner_text()
    assert snippet == "あ" * 200 + "…"


def test_export_includes_budget_stop_and_personal_sources_but_not_when_shared(page, web_base_url, tmp_path):
    _open(page, web_base_url, stream_events=_answer_events(_MANY_CANDIDATES_ANSWER))
    answer = {**_MANY_CANDIDATES_ANSWER, "lens": "qa",
              "data": {"evidence_packet": {"stop_reason": "turns_exhausted"}}}
    msgs = [{"role": "user", "content": "質問"}, {"role": "assistant", "answer": answer}]
    texts = []
    for shared in (False, True):
        with page.expect_download() as dl_info:
            page.evaluate(
                "async ([msgs, shared]) => { const m = await import('/chat/menus.js'); m.exportMessages('t', msgs, 'txt', shared); }",
                [msgs, shared])
        path = tmp_path / f"export{int(shared)}.txt"
        dl_info.value.save_as(path)
        texts.append(path.read_text(encoding="utf-8"))
    own, shared_txt = texts
    assert "調査の上限に達したため、途中までの結果で答えています" in own and "調査の上限に達したため" in shared_txt
    assert "個人メモ.txt" in own and "個人メモ.txt" not in shared_txt
