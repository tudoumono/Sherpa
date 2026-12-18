"""範囲の 3 つの値（未選択・全体・部分選択）の契約テスト。

「未選択（空・未指定）は共有資料を一切見ない」「全体は明示の値（`scope.ALL`）だけ」「部分選択は選んだフォルダだけ」を、
grep・ES・グラフの述語・一覧・原本の読み取り・道具の振り分け・MCP の環境・サンドボックスの deny・外部 API の入口で確かめる。
指定の漏れ（`None`・空 list）が全体の検索にならず、見ない側に倒れることが対象。
"""
from __future__ import annotations

import pathlib

import pytest
from fastapi import HTTPException

from sherpa import documents, es_priority, grep_tool, mcp_context, path_rules, rg_search, scope, scope_sel, worlds
from sherpa.es import search as es_search
from sherpa.ext.common import request_scope
from sherpa.ingest import world_neo4j
from sherpa.parts.read.kb_tools import dispatch
from sherpa.providers.codex import sandbox

pytestmark = [pytest.mark.usefixtures("upstream_only_registry")]

WORLD = "tw"
NEEDLE = "ZZNEEDLE"


@pytest.fixture
def world(monkeypatch, tmp_path):
    root = tmp_path / "world"
    for rel in ("a/one.txt", "a/sub/two.txt", "b/three.txt"):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"head\n{NEEDLE} {rel}\n", encoding="utf-8")
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setattr(worlds, "world_dir", lambda w: root)
    monkeypatch.setattr(worlds, "archives_dir", lambda w: tmp_path / "no-archives")
    monkeypatch.setattr(path_rules, "rules_for", lambda w: path_rules.EMPTY)
    return root


def _docs(hits) -> set:
    return {h["doc_id"] for h in hits}


# ---- 値の型 ----

def test_all_is_explicit_and_never_falls_out_of_an_omitted_value():
    assert scope_sel.is_all(scope_sel.ALL) and not scope_sel.is_all([]) and not scope_sel.is_all(None)
    assert scope_sel.is_none(None) and scope_sel.is_none([]) and scope_sel.is_none(["", " / "])
    assert not scope_sel.is_none(["a"]) and not scope_sel.is_none(scope_sel.ALL)
    assert list(scope_sel.ALL) == []  # 取り違えて走査しても、見ない側に倒れる
    assert scope_sel.from_wire([], False) == [] and scope_sel.from_wire(["a/"], False) == ["a"]
    assert scope_sel.from_wire([], True) is scope_sel.ALL
    assert scope_sel.source_of(None) == "none" and scope_sel.source_of(scope_sel.ALL) == "all"
    assert scope_sel.source_of(["a"]) == "explicit"


def test_scope_meta_restores_by_source_not_by_empty_paths():
    assert scope_sel.from_meta({"source": "all", "scope_paths": []}) is scope_sel.ALL
    assert scope_sel.from_meta({"source": "explicit", "scope_paths": ["a"]}) == ["a"]
    assert scope_sel.from_meta({"source": "none", "scope_paths": []}) == []
    assert scope_sel.from_meta({"scope_paths": []}) == []  # source が無い記録は全体にしない
    assert scope_sel.from_meta(None) == []


def test_in_scope_three_values():
    assert scope.in_scope("a/x.md", scope.ALL)
    assert not scope.in_scope("a/x.md", None) and not scope.in_scope("a/x.md", [])
    assert scope.in_scope("a/x.md", ["a"]) and not scope.in_scope("b/x.md", ["a"])
    assert scope.filter_items([{"name": "n"}], []) == []
    assert scope.filter_items([{"name": "n"}], scope.ALL) == [{"name": "n"}]


# ---- grep ----

@pytest.mark.parametrize("engine", ["auto", "python"])
def test_grep_unselected_reads_nothing(world, engine):
    if engine == "auto" and rg_search.find_rg() is None:
        pytest.skip("rg が無い")
    assert grep_tool.grep_search(NEEDLE, WORLD, engine=engine) == []
    assert grep_tool.grep_search(NEEDLE, WORLD, scope_paths=[], engine=engine) == []


@pytest.mark.parametrize("engine", ["auto", "python"])
def test_grep_all_only_when_explicit_and_partial_only_selected(world, engine):
    if engine == "auto" and rg_search.find_rg() is None:
        pytest.skip("rg が無い")
    assert _docs(grep_tool.grep_search(NEEDLE, WORLD, scope_paths=scope.ALL, engine=engine)) == {
        "a/one.txt", "a/sub/two.txt", "b/three.txt"}
    assert _docs(grep_tool.grep_search(NEEDLE, WORLD, scope_paths=["a"], engine=engine)) == {
        "a/one.txt", "a/sub/two.txt"}


def test_grep_with_explicit_roots_is_not_a_shared_scope(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "mine.txt").write_text(f"{NEEDLE} mine\n", encoding="utf-8")
    assert grep_tool.grep_search(NEEDLE, WORLD, roots=[ws], engine="python")  # 個人ワークスペースは根の全体


# ---- ES ----

def test_es_filters_never_match_everything_for_unselected():
    rules = path_rules.EMPTY
    assert es_priority.scope_filters(rules, None) == [{"match_none": {}}]
    assert es_priority.scope_filters(rules, []) == [{"match_none": {}}]
    assert es_priority.scope_filters(rules, scope.ALL) == []
    assert es_priority.scope_filters(rules, ["a"]) == [{"terms": {"scopes": ["a"]}}]


def test_es_search_does_not_touch_es_for_unselected(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("未選択で ES へ触った")
    monkeypatch.setattr(es_search.base, "available", boom)
    assert es_search.search(WORLD, "q", scope_paths=None) == ([], None)
    assert es_search.search(WORLD, "q", scope_paths=[], vector=False) == ([], None)
    assert es_search.search_knn_only(WORLD, "q", scope_paths=[]) == ([], None)
    assert es_search.search_exact(WORLD, ["X"], scope_paths=None) == ([], None)


# ---- グラフ ----

def test_graph_prefix_param_three_values():
    assert world_neo4j.prefix_param(scope.ALL) == []
    assert world_neo4j.prefix_param(["a/", "b"]) == ["a", "b"]
    none = world_neo4j.prefix_param(None)
    assert none and none == world_neo4j.prefix_param([])  # どのパスにも当たらない値（空＝全体にしない）
    assert not any(p.startswith(n) for n in none for p in ("a/x", "b"))


# ---- 一覧・原本の読み取り・道具 ----

def test_scope_rel_set_unselected_is_empty(world):
    assert documents.scope_rel_set(WORLD, []) == set()
    assert documents.scope_rel_set(WORLD, scope.ALL) == {"a/one.txt", "a/sub/two.txt", "b/three.txt"}
    assert documents.scope_rel_set(WORLD, ["b"]) == {"b/three.txt"}


@pytest.mark.parametrize("name,args", [
    ("ripgrep_search", {"query": NEEDLE}), ("list_docs", {}), ("glob_search", {"pattern": "*"}),
    ("folder_tree", {}), ("read_doc", {"doc_id": "a/one.txt"}), ("read_around", {"doc_id": "a/one.txt", "line": 1}),
    ("doc_outline", {"doc_id": "a/one.txt"}), ("es_search", {"query": NEEDLE}),
    ("graph_resolve", {"name": "X"}), ("name_lookup", {"name": "X"}),
    ("file_head", {"doc_id": "a/one.txt"}), ("pdf_pages", {"doc_id": "a/x.pdf"}),
])
def test_every_kb_tool_refuses_unselected(world, name, args):
    for sp in (None, []):
        result = dispatch.run_tool(name, args, WORLD, sp)[0]
        assert result["error"] == "scope_not_selected"


def test_kb_tools_run_for_all_and_refuse_out_of_scope_docs(world):
    got = dispatch.run_tool("list_docs", {}, WORLD, scope.ALL)[0]
    assert {d["rel_path"] for d in got.get("docs", [])} >= set() and "error" not in got
    res = dispatch.run_tool("read_doc", {"doc_id": "b/three.txt"}, WORLD, ["a"])[0]
    assert "error" in res  # 部分選択の外は読まない


def test_verify_doc_exists_requires_a_scope():
    from sherpa.parts.read.kb_tools import doc_paths
    with pytest.raises(TypeError):
        doc_paths.verify_doc_exists("a/one.txt", WORLD)  # 範囲の指定漏れを引数の欠落で止める


# ---- MCP・サンドボックス ----

def test_mcp_context_scope_is_all_only_by_the_explicit_flag():
    assert mcp_context.McpContext({}).scope == []
    assert mcp_context.McpContext({"SHERPA_MCP_SCOPE": "a\nb"}).scope == ["a", "b"]
    assert mcp_context.McpContext({"SHERPA_MCP_SCOPE_ALL": "1"}).scope is scope.ALL


def test_mcp_env_carries_the_all_flag(monkeypatch):
    from sherpa.providers.codex import mcp
    monkeypatch.setattr(mcp, "_abs_kb_or_derived", lambda v, d: d)
    for sp, key in ((scope.ALL, "SHERPA_MCP_SCOPE_ALL"), (["a", "b"], "SHERPA_MCP_SCOPE")):
        env = mcp._mcp_env(WORLD, sp)
        assert key in env
    env = mcp._mcp_env(WORLD, [])
    assert "SHERPA_MCP_SCOPE_ALL" not in env and "SHERPA_MCP_SCOPE" not in env


def test_sandbox_denies_every_root_for_unselected(tmp_path):
    root = tmp_path / "kb"
    (root / "a").mkdir(parents=True)
    (root / "b").mkdir()
    assert sandbox._scope_deny_entries([str(root)], scope.ALL) == []
    assert sandbox._scope_deny_entries([str(root)], []) == [str(root.resolve())]
    assert sandbox._scope_deny_entries([str(root)], None) == [str(root.resolve())]
    deny = sandbox._scope_deny_entries([str(root)], ["a"])
    assert str((root / "b").resolve()) in deny and str((root / "a").resolve()) not in deny


# ---- 外部 API の入口 ----

def test_external_request_scope_requires_one_of_all_or_paths():
    with pytest.raises(HTTPException) as e:
        request_scope([], False)
    assert e.value.status_code == 422
    with pytest.raises(HTTPException) as e:
        request_scope(["a"], True)
    assert e.value.status_code == 422
    assert request_scope([], True) is scope.ALL
    assert request_scope(["a/", "a"], False) == ["a"]


def test_unselected_layer_default_is_none(world):
    from sherpa import layer
    sm = layer.scope_with_layer(None, world=WORLD, lens="qa")
    assert sm["source"] == "none" and sm["scope_paths"] == []


def test_dummy_world_dir_is_a_path(world):
    assert isinstance(world, pathlib.Path)
