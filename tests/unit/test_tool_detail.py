"""調査中と履歴で、対象・読取位置を区別し、空の括弧や非公開の引数を出さない。"""
import subprocess
from pathlib import Path

import pytest

from sherpa import scope_sel
from sherpa.providers.codex import codex_attempt, tool_detail


@pytest.mark.parametrize("tool,args,expected", [
    ("folder_tree", {}, ["選択範囲全体", "最大3階層"]),
    ("folder_tree", {"depth": 20, "offset": 10, "path_prefix": "a"}, ["「a」", "最大10階層", "11件目から"]),
    ("list_docs", {"name_pattern": "案", "state": "unreadable"}, ["案", "読み取り不可"]),
    ("es_search", {"exact": ["ID01", "ID02"]}, ["完全一致", "ID01", "ID02"]),
    ("ripgrep_search", {"query": "該当語", "path_prefix": "a"}, ["該当語", "a 内"]),
    ("read_around", {"doc_id": "a/data.txt", "line": 20}, ["a/data.txt", "20行目の前後"]),
    ("read_doc", {"doc_id": "a/data.txt", "start_line": 10, "start_char": 12}, ["10行目", "13文字目"]),
    ("read_doc", {"doc_id": "a/demo.txt", "start_char": 500}, ["1行目の501文字目から"]),
    ("docx_paragraphs", {"doc_id": "a/demo.docx", "table_row_start": 50}, ["表1から", "各表の51行目"]),
    ("docx_paragraphs", {"doc_id": "a/demo.docx", "start": 200, "table_start": 0}, ["201段落目", "表1から"]),
    ("xlsx_range", {"doc_id": "a/demo.xlsx", "sheet": "計画", "range": "D1:E8"}, ["計画", "D1:E8"]),
    ("docx_paragraphs", {"doc_id": "a/demo.docx", "start": 3}, ["4段落目"]),
    ("pptx_slides", {"doc_id": "a/demo.pptx", "pages": "1-5"}, ["スライド 1-5"]),
    ("pdf_page_ocr", {"doc_id": "a/demo.pdf", "page": 4}, ["4ページ目"]),
    ("pdf_bookmarks", {"doc_id": "a/demo.pdf", "offset": 4}, ["5件目から"]),
])
def test_detail(tool, args, expected):
    detail = tool_detail.describe(tool, args, ["a"])
    assert all(part in detail for part in expected)


def test_no_empty_marker_or_private_argument():
    for tool in codex_attempt._TOOL_LABELS:
        detail = tool_detail.describe(tool, {}, scope_sel.ALL)
        assert detail.strip() and "「」" not in detail
    for tool, args in (
        ("personal_search", {"terms": ["hidden"]}),
        ("personal_read", {"id": "personal:hidden"}),
        ("es_search", {"exact": ["hidden"]}),
        ("graph_impact", {"canonical_id": "hidden"}),
        ("list_docs", {"name_pattern": "hidden"}),
        ("compare_documents", {"left_doc_id": "hidden"}),
        ("read_doc", {"doc_id": "outside/hidden"}),
        ("unknown", {"query": "hidden"}),
    ):
        assert "hidden" not in tool_detail.describe(tool, args, ["a"], private=True)
    assert "選択なし" in tool_detail.describe("folder_tree", {}, [])


def test_previous_history_and_live_chips():
    script = r"""
    const assert = require('node:assert/strict');
    globalThis.Sherpa = {esc:s=>s.replaceAll('<','&lt;')};
    const src = require('node:fs').readFileSync('web/chat/trace-tree.js','utf8');
    (async () => {
      const {_renderDetail} = await import('data:text/javascript;base64,'+Buffer.from(src).toString('base64'));
      const el = {};
      const show = detail => _renderDetail(el,{kind:'tool',detail});
      assert.equal(show('「 」'),'対象の記録なし');
      assert.equal(el.textContent,'対象の記録なし');
      show('「<demo>」　続き（11件目から）');
      assert.match(el.innerHTML,/&lt;demo>/);
      assert.match(el.innerHTML,/11件目から/);
    })();
    """
    subprocess.run(["node", "-e", script], cwd=Path(__file__).resolve().parents[2], check=True)


@pytest.mark.parametrize("tool", ["pdf_pages", "personal_read"])
def test_page_text_continuation(tool):
    args = {"doc_id": "demo.pdf", "pages": "2", "text_offset": 20000}
    assert "ページ 2　続き（20001文字目から）" in tool_detail.describe(tool, args, scope_sel.ALL)


def test_markup_search_is_not_changed():
    assert tool_detail.describe("ripgrep_search", {"query": "<table>"}, scope_sel.ALL) == "「<table>」"


def test_impact_page_kept_on_completion():
    from types import SimpleNamespace

    ctx = SimpleNamespace(personal=False, personal_facts=None, world="demo")
    st = SimpleNamespace(sp=scope_sel.ALL, mcp_graph_results=[])
    item = {"status": "completed", "result": {"content": [{"text": '{"impact":[],"count":0}'}]}}
    for part, label in [("flow", "流れの候補"), ("related_documents", "関連資料"), ("impact", "影響先")]:
        args = {"canonical_id": "hidden", "offset": 100, "part": part}
        for done in (False, True):
            node = codex_attempt._mcp_tool_node(ctx, st, {}, item, "graph_impact", args, done, "demo")
            assert label + "の続き（101件目から）" in node["detail"]
            assert "hidden" not in node["detail"]
