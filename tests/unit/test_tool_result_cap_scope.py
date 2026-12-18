"""範囲の 3 値（未選択・全体・一部）で、無い資料の一覧・ファイルの先頭の行・当たった資料の一覧・一覧の道具・同じ呼び出しの短い返しが、
範囲の外の共有資料の名前を出さないことの単体試験。v1 フィクスチャを使う。"""
from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")
os.environ.setdefault("SHERPA_DISABLE_EMBED", "1")
os.environ["SHERPA_MCP_WORLD"] = "v1"
from sherpa import mcp_server as M
from sherpa import scope_sel
from sherpa.parts.read.kb_tools import graph_run, missing_doc

_PART = "4期/03_開発"
_SRC = "4期/03_開発/01_ソース/BILLGEN.cbl"
_ALL_NAMES = ("4期/01_標準", "4期/02_設計", "4期/02_保守", "4期/00_共通", "4期/04_運用")


@pytest.fixture(autouse=True)
def _ledger(monkeypatch):
    """取り込みの台帳（DB）の行を、v1 フィクスチャを歩いた一覧から作って差し替える（prefix の配下だけ返す）。"""
    from sherpa import doc_ledger
    rows = [{"name": r["name"], "doctype": r.get("doctype"), "branch": r.get("branch"), "status": r.get("state")}
            for r in doc_ledger.listing_documents("v1").rows]

    def fake(world, *, prefixes=None, deadline):
        return [r for r in rows if not prefixes or any(r["name"].startswith(p + "/") for p in prefixes)]
    monkeypatch.setattr(doc_ledger, "ledger_rows", fake)


def _plain(r) -> bool:
    return r == {"error": missing_doc.INVALID_DOC_MESSAGE}


def test_same_folder_follows_the_three_scope_values():
    missing = "4期/03_開発/01_ソース/無い.cbl"
    assert _plain(missing_doc.invalid_doc_result("v1", missing, [], None, deadline=None))
    assert _plain(missing_doc.invalid_doc_result("v1", missing, None, None, deadline=None))
    every = missing_doc.invalid_doc_result("v1", missing, scope_sel.ALL, None, deadline=None)["same_folder"]
    part = missing_doc.invalid_doc_result("v1", missing, [_PART], None, deadline=None)["same_folder"]
    assert every == part and _SRC in part["docs"]
    assert _plain(missing_doc.invalid_doc_result("v1", "4期/01_標準/無い.md", [_PART], None, deadline=None))


def test_same_folder_does_not_climb_out_of_a_partial_scope():
    got = missing_doc.invalid_doc_result("v1", "4期/03_開発/新しい/無い.cbl", [_PART], None, deadline=None)["same_folder"]
    assert got["folder"] == _PART and got["folders"] == ["4期/03_開発/01_ソース"]
    deeper = missing_doc.invalid_doc_result("v1", "4期/03_開発/01_ソース/新/無い.cbl", ["4期/03_開発/01_ソース"], None, deadline=None)
    names = deeper["same_folder"]["docs"] + deeper["same_folder"]["folders"]
    assert names and all(n.startswith("4期/03_開発/01_ソース/") for n in names)
    top = missing_doc.invalid_doc_result("v1", "4期/無い.md", [_PART], None, deadline=None)
    assert _plain(top)


def test_the_head_reader_follows_the_three_scope_values():
    assert graph_run._head_reader("v1", [], None)(_SRC) is None
    assert graph_run._head_reader("v1", None, None)(_SRC) is None
    assert graph_run._head_reader("v1", scope_sel.ALL, None)(_SRC)
    assert graph_run._head_reader("v1", [_PART], None)(_SRC)
    assert graph_run._head_reader("v1", ["4期/01_標準"], None)(_SRC) is None


def _scope_env(monkeypatch, value):
    monkeypatch.delenv("SHERPA_MCP_SCOPE_ALL", raising=False)
    monkeypatch.delenv("SHERPA_MCP_SCOPE", raising=False)
    if value is scope_sel.ALL:
        monkeypatch.setenv("SHERPA_MCP_SCOPE_ALL", "1")
    elif value:
        monkeypatch.setenv("SHERPA_MCP_SCOPE", "\n".join(value))


def _call(name, args):
    resp = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    return resp["result"]["content"][0]["text"]


@pytest.mark.parametrize("value", [[], scope_sel.ALL, [_PART]], ids=["none", "all", "part"])
def test_search_lists_and_short_replies_name_only_docs_in_scope(monkeypatch, value):
    _scope_env(monkeypatch, value)
    texts = [_call("ripgrep_search", {"query": "PROGRAM-ID"}), _call("ripgrep_search", {"query": "PROGRAM-ID"}),
             _call("list_docs", {}), _call("list_docs", {}),
             _call("read_doc", {"doc_id": "4期/03_開発/01_ソース/無い.cbl"})]
    search, again, listing, listing_again, missing = (json.loads(t) for t in texts)
    if value == []:   # 未選択は共有資料を見ない（失敗の結果は短くしない・名前を出さない）
        assert all("error" in b for b in (search, again, listing, listing_again, missing))
        assert "same_folder" not in missing and all("4期" not in t for t in texts)
        return
    assert "same_as_call" in again and "same_as_call" in listing_again   # 2 回目は短い返し
    matched = [d["doc_id"] for d in search.get("matched_docs", [])]
    listed = [d["rel_path"] for d in listing["docs"]]
    if value is scope_sel.ALL:
        assert matched and any(not n.startswith(_PART) for n in listed) and "same_folder" in missing
    else:
        assert matched and listed and all(n.startswith(_PART + "/") for n in matched + listed)
        assert "same_folder" in missing
        assert all(name not in t for t in texts for name in _ALL_NAMES)
