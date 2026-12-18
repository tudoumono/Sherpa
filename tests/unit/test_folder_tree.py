"""K6（`folder_tree`）の受け入れ条件テスト。

正典: `docs/archive/2026-09-04-グラフのソース正典化.md` §3 K6・§4b S1。木の集計本体
（`sherpa/folder_tree.py`）は `doc_ledger.documents_for()` を monkeypatch した合成データで
精密に固定する（深さクランプ・per-フォルダ打切り・列挙件数の安全弁は fixtures の実木では
境界条件を作りにくいため）。配線（`tool_dispatch.run_tool`/
`mcp_server._tool_defs`）は実 fixtures（`v1`）で最小限の統合テストを添える。
"""
from __future__ import annotations

import os
from sherpa import scope_sel

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

from sherpa import folder_tree, mcp_result_clip, mcp_server, tool_dispatch; from sherpa.es import base as es_base  # noqa: E402


def _rows(*names_and_branch):
    """`doc_ledger.documents_for()` の戻り値相当（`name`＝rel_path・`branch` 省略時 "docs"）。"""
    out = []
    for item in names_and_branch:
        name, branch = item if isinstance(item, tuple) else (item, "docs")
        out.append({"name": name, "branch": branch, "doctype": "設計書", "state": "ready"})
    return out


_SAMPLE = _rows(
    "top/a/f1.md", "top/a/f2.md", "top/a/deep/f3.md", "top/b/f4.md",
    "other/f5.md", "loose.md",
)


def _patch(monkeypatch, rows):
    monkeypatch.setattr(folder_tree.doc_ledger, "documents_for",
                        lambda world, deadline=None: rows)


def _budget_for(n, **build_kw):
    """先頭 n 件のフォルダを返したページの JSON 実バイト数に少し足した、その件数だけが収まる予算。"""
    import json
    full = folder_tree.build("v1", {}, **{"scope_paths": scope_sel.ALL, **build_kw})
    page = {**full, "folders": full["folders"][:n], "folders_truncated": True, "next_offset": n}
    return len(json.dumps(page, ensure_ascii=False).encode("utf-8")) + 8   # 次の 1 件は入らない余裕


# ---- build(): 集計の形 ----

def test_build_aggregates_direct_total_and_subfolder_counts(monkeypatch):
    _patch(monkeypatch, _SAMPLE)
    res = folder_tree.build("v1", {}, scope_paths=scope_sel.ALL)
    by_path = {f["path"]: f for f in res["folders"]}
    assert set(by_path) == {"top", "top/a", "top/a/deep", "top/b", "other"}

    assert by_path["top"] == {"path": "top", "depth": 1, "direct_files": 0,
                              "total_files": 4, "subfolders": 2, "truncated": False}
    assert by_path["top/a"] == {"path": "top/a", "depth": 2, "direct_files": 2,
                                "total_files": 3, "subfolders": 1, "truncated": False}
    assert by_path["top/a/deep"] == {"path": "top/a/deep", "depth": 3, "direct_files": 1,
                                     "total_files": 1, "subfolders": 0, "truncated": False}
    assert by_path["top/b"] == {"path": "top/b", "depth": 2, "direct_files": 1,
                                "total_files": 1, "subfolders": 0, "truncated": False}
    assert by_path["other"] == {"path": "other", "depth": 1, "direct_files": 1,
                                "total_files": 1, "subfolders": 0, "truncated": False}
    assert res["count"] == 5 and res["folders_truncated"] is False
    assert res["path_prefix"] == "" and res["depth"] == 3


def test_build_loose_root_file_creates_no_folder_entry(monkeypatch):
    """path_prefix 直下の裸ファイル（フォルダを持たない）はどのフォルダ集計にも現れない。"""
    _patch(monkeypatch, _rows("loose.md"))
    res = folder_tree.build("v1", {}, scope_paths=scope_sel.ALL)
    assert res["folders"] == [] and res["count"] == 0


def test_build_depth_cutoff_marks_boundary_folder_truncated_but_keeps_real_subfolder_count(monkeypatch):
    """深さ上限に達し、まだ配下（deep）があるフォルダ（top/a）は truncated=True。
    total_files/subfolders は depth に関わらず正しい実数のまま（過小申告しない）。"""
    _patch(monkeypatch, _SAMPLE)
    res = folder_tree.build("v1", {"depth": 2}, scope_paths=scope_sel.ALL)
    by_path = {f["path"]: f for f in res["folders"]}
    assert set(by_path) == {"top", "top/a", "top/b", "other"}   # top/a/deep は depth=2 で打ち切り
    assert by_path["top/a"]["truncated"] is True                # 深さ上限に達しまだ配下がある
    assert by_path["top/a"]["subfolders"] == 1                  # 打ち切っても実数は正しい
    assert by_path["top/a"]["total_files"] == 3                 # deep 配下の f3 も再帰件数に含む
    assert by_path["top"]["truncated"] is False                 # depth に達していないので打切りではない


def test_build_depth_clamped_to_1_and_10(monkeypatch):
    _patch(monkeypatch, _SAMPLE)
    assert folder_tree.build("v1", {"depth": 0}, scope_paths=scope_sel.ALL)["depth"] == 1
    assert folder_tree.build("v1", {"depth": -5}, scope_paths=scope_sel.ALL)["depth"] == 1
    assert folder_tree.build("v1", {"depth": 999}, scope_paths=scope_sel.ALL)["depth"] == 10
    assert folder_tree.build("v1", {"depth": "not-a-number"}, scope_paths=scope_sel.ALL)["depth"] == 3   # 既定へフォールバック
    assert folder_tree.build("v1", {}, scope_paths=scope_sel.ALL)["depth"] == 3


def test_build_path_prefix_scopes_and_rebases_depth(monkeypatch):
    _patch(monkeypatch, _SAMPLE)
    res = folder_tree.build("v1", {"path_prefix": "top"}, scope_paths=scope_sel.ALL)
    by_path = {f["path"]: f for f in res["folders"]}
    assert set(by_path) == {"top/a", "top/a/deep", "top/b"}   # "other"/"top" 自体は対象外
    assert by_path["top/a"]["depth"] == 1                     # prefix からの相対深さで再基準化
    assert by_path["top/a/deep"]["depth"] == 2


def test_build_entries_truncated_by_safety_valve_reports_total_count(monkeypatch):
    rows = _rows(*[f"f{i}/x.md" for i in range(5)])           # f0..f4 の5フォルダ
    _patch(monkeypatch, rows)
    orig = folder_tree._MAX_FOLDERS
    folder_tree._MAX_FOLDERS = 2
    try:
        res = folder_tree.build("v1", {}, scope_paths=scope_sel.ALL)
        assert res["count"] == 5                              # 打ち切り前の総フォルダ数
        assert len(res["folders"]) == 2                        # 安全弁で2件だけ返す
        assert res["folders_truncated"] is True
    finally:
        folder_tree._MAX_FOLDERS = orig


def test_build_entries_truncated_by_byte_budget_reports_total_count(monkeypatch):
    """RV是正（rv-periphery #2）: `tool_result_max_bytes` の実効値までエントリ単位で詰め、
    件数上限（`_MAX_FOLDERS`）に達していなくてもバイト予算超過で打ち切る。`count` は打切り前の
    総数のまま・`folders_truncated` はバイト打切りでも真になる（黙って一部だけ返さない）。"""
    rows = _rows(*[f"f{i}/x.md" for i in range(5)])           # f0..f4 の5フォルダ
    _patch(monkeypatch, rows)
    res = folder_tree.build("v1", {}, tool_result_max_bytes=_budget_for(3), scope_paths=scope_sel.ALL)   # 3 件分の実バイト数
    assert res["count"] == 5                                    # 打ち切り前の総フォルダ数は不変
    assert len(res["folders"]) == 3                             # 3エントリ分でバイト予算を使い切る
    assert res["folders_truncated"] is True


def _walk_pages(monkeypatch, n, **kw):
    """next_offset を渡し直して最後まで取り、(取得した path 列, ページ数) を返す。"""
    _patch(monkeypatch, _rows(*[f"f{i:02d}/x.md" for i in range(n)]))
    seen, off, pages = [], 0, 0
    while True:
        res = folder_tree.build("v1", {"offset": off} if off else {}, **{"scope_paths": scope_sel.ALL, **kw})
        seen += [f["path"] for f in res["folders"]]
        pages += 1
        if res["next_offset"] is None:
            assert res["folders_truncated"] is False
            return seen, pages
        assert res["folders_truncated"] is True
        assert res["next_offset"] > off  # 進まない続きを返さない
        off = res["next_offset"]


def test_next_offset_continues_after_safety_valve_without_gap_or_duplicate(monkeypatch):
    monkeypatch.setattr(folder_tree, "_MAX_FOLDERS", 3)
    seen, pages = _walk_pages(monkeypatch, 8)
    assert seen == [f"f{i:02d}" for i in range(8)] and pages == 3


def test_next_offset_is_recomputed_when_byte_budget_cuts_the_page(monkeypatch):
    _patch(monkeypatch, _rows(*[f"f{i:02d}/x.md" for i in range(8)]))
    seen, pages = _walk_pages(monkeypatch, 8, tool_result_max_bytes=_budget_for(3))   # 1 ページ 3 件
    assert seen == [f"f{i:02d}" for i in range(8)] and pages == 3


def test_byte_budget_smaller_than_one_path_still_advances(monkeypatch):
    seen, pages = _walk_pages(monkeypatch, 3, tool_result_max_bytes=1)
    assert seen == ["f00", "f01", "f02"] and pages == 3


def test_offset_past_the_end_returns_empty_without_next_offset(monkeypatch):
    _patch(monkeypatch, _SAMPLE)
    res = folder_tree.build("v1", {"offset": 99}, scope_paths=scope_sel.ALL)
    assert res["folders"] == [] and res["next_offset"] is None and res["count"] == 5


def test_bad_offset_is_treated_as_zero(monkeypatch):
    _patch(monkeypatch, _SAMPLE)
    for bad in (-3, "x", None):
        assert len(folder_tree.build("v1", {"offset": bad}, scope_paths=scope_sel.ALL)["folders"]) == 5


def test_build_default_byte_budget_used_when_not_specified(monkeypatch):
    """`tool_result_max_bytes` 省略時はモジュール既定（`_DEFAULT_TOOL_RESULT_MAX_BYTES`）を使う
    ——少数フォルダの通常呼び出しでは打ち切りが発生しない（既存動作の非破壊確認）。"""
    _patch(monkeypatch, _SAMPLE)
    res = folder_tree.build("v1", {}, scope_paths=scope_sel.ALL)
    assert res["folders_truncated"] is False
    assert len(res["folders"]) == 5


def test_run_tool_forwards_tool_result_max_bytes_to_folder_tree(monkeypatch):
    """`run_tool` は run 単位で解決した実効バイト予算（`tr_max_bytes`）をそのまま `folder_tree.
    build` へ転送する（他ツール＝doc_outline 等と同じ配線）。"""
    rows = _rows(*[f"f{i}/x.md" for i in range(5)])
    _patch(monkeypatch, rows)
    result, _docs, _cites, _cards = tool_dispatch.run_tool(
        "folder_tree", {}, "v1", scope_sel.ALL, tool_result_max_bytes=_budget_for(3))
    assert result["count"] == 5
    assert len(result["folders"]) == 3
    assert result["folders_truncated"] is True


def test_build_scope_paths_filters_before_counting(monkeypatch):
    _patch(monkeypatch, _SAMPLE)
    res = folder_tree.build("v1", {}, scope_paths=["top"])
    assert {f["path"] for f in res["folders"]} == {"top", "top/a", "top/a/deep", "top/b"}


def test_build_layer_docs_excludes_source_branch_files(monkeypatch):
    rows = _rows(("top/a/doc.md", "docs"), ("top/a/prog.cbl", "source"))
    _patch(monkeypatch, rows)
    res_docs = folder_tree.build("v1", {}, layer="docs", scope_paths=scope_sel.ALL)
    by_path = {f["path"]: f for f in res_docs["folders"]}
    assert by_path["top/a"]["total_files"] == 1                # source 側は数えない

    res_code = folder_tree.build("v1", {}, layer="code", scope_paths=scope_sel.ALL)
    by_path_code = {f["path"]: f for f in res_code["folders"]}
    assert by_path_code["top/a"]["total_files"] == 1            # docs 側は数えない


# ---- run_tool 配線（scope/layer/フォルダは docs に足さない）----

def test_run_tool_dispatches_and_does_not_add_folders_to_citation_docs(monkeypatch):
    _patch(monkeypatch, _SAMPLE)
    result, docs, cites, cards = tool_dispatch.run_tool("folder_tree", {}, "v1", scope_sel.ALL)
    assert result["count"] == 5
    assert docs == set() and cites == [] and cards == []       # フォルダは doc_id ではない


def test_run_tool_forwards_layer_to_folder_tree(monkeypatch):
    rows = _rows(("top/a/doc.md", "docs"), ("top/a/prog.cbl", "source"))
    _patch(monkeypatch, rows)
    result, _docs, _cites, _cards = tool_dispatch.run_tool("folder_tree", {}, "v1", scope_sel.ALL, layer="code")
    by_path = {f["path"]: f for f in result["folders"]}
    assert by_path["top/a"]["total_files"] == 1


# ---- ツール登録（§5 の各配線箇所）----


def test_registered_in_mcp_tool_defs(monkeypatch):
    monkeypatch.delenv("SHERPA_MCP_ASK_DISABLED", raising=False)
    names = [d["name"] for d in mcp_server._tool_defs()]
    assert "folder_tree" in names


def test_mcp_tool_defs_es_search_still_placed_right_after_ripgrep_search(monkeypatch):
    """K6 で folder_tree を list_docs の直後に挿入したことで es_search の insert index がずれる
    退行を防ぐ（`insert_at`/固定 index を触るときの既知の罠・GEN-DIFF の教訓と同型）。"""
    monkeypatch.delenv("SHERPA_MCP_ASK_DISABLED", raising=False)
    monkeypatch.setattr(es_base, "available", lambda: True)
    names = [d["name"] for d in mcp_server._tool_defs()]
    assert names.index("es_search") == names.index("ripgrep_search") + 1




def test_page_fits_the_byte_budget_by_serialized_entries(monkeypatch):
    import json
    _patch(monkeypatch, _rows(*[f"folder{i:04d}/x.md" for i in range(600)]))
    seen, off = [], 0
    while True:
        res = folder_tree.build("v1", {"offset": off} if off else {}, tool_result_max_bytes=36000, scope_paths=scope_sel.ALL)
        assert len(json.dumps(res, ensure_ascii=False).encode("utf-8")) <= 36000
        seen += [f["path"] for f in res["folders"]]
        if res["next_offset"] is None:
            break
        off = res["next_offset"]
    assert seen == [f"folder{i:04d}" for i in range(600)]


def test_mcp_search_budget_applies_to_folder_tree_and_graph_neighbors(monkeypatch):
    monkeypatch.setenv("SHERPA_MCP_SEARCH_BUDGET_BYTES", "36000")
    monkeypatch.delenv("SHERPA_MCP_TOOL_BUDGET_BYTES", raising=False)
    assert mcp_result_clip._tool_budget_bytes("folder_tree") == 36000
    assert mcp_result_clip._tool_budget_bytes("graph_neighbors") == 36000
