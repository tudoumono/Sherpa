"""ripgrep_search・glob_search の path_prefix は範囲の内側だけを狭め、範囲の外・`..` は断る。知らない引数は黙って無視しない。"""
from __future__ import annotations

import json
import os

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

from sherpa import agentic_search, mcp_server, tool_dispatch as TD  # noqa: E402

_TOP = "4期"
_DESIGN, _DEV = f"{_TOP}/02_設計", f"{_TOP}/03_開発"


def _rg(prefix, scope):
    return TD.run_tool("ripgrep_search", {"query": "TAX-RATE", "path_prefix": prefix}, "v1", scope)[0]


def _glob(prefix, scope):
    return TD.run_tool("glob_search", {"pattern": "**/*", "path_prefix": prefix}, "v1", scope)[0]


def test_schemas_declare_path_prefix():
    assert "path_prefix" in agentic_search._PARAMS_SEARCH["properties"]
    assert "path_prefix" in agentic_search._PARAMS_GLOB["properties"]


def test_ripgrep_prefix_inside_scope_narrows_hits():
    wide = _rg("", [_TOP])
    narrow = _rg(_DEV, [_TOP])
    assert narrow["hits"] and {h["doc_id"].startswith(_DEV + "/") for h in narrow["hits"]} == {True}
    assert len(narrow["hits"]) < len(wide["hits"])


def test_glob_prefix_inside_scope_narrows_paths():
    res = _glob(_DEV, [_TOP])
    assert res["paths"] and all(p.startswith(_DEV + "/") for p in res["paths"])
    assert res["count"] < _glob("", [_TOP])["count"]


def test_prefix_outside_scope_is_an_error_not_a_widening():
    for res in (_rg(_DEV, [_DESIGN]), _glob(_DEV, [_DESIGN])):
        assert res.get("error") and not res.get("hits") and not res.get("paths")


def test_prefix_with_dotdot_or_absolute_is_an_error():
    for bad in (f"{_DESIGN}/../03_開発", "../", "/etc"):
        for res in (_rg(bad, [_TOP]), _glob(bad, [_TOP])):
            assert res.get("error") and not res.get("hits") and not res.get("paths")


def test_unknown_argument_is_refused_by_the_mcp_server():
    for name, args in (("ripgrep_search", {"query": "x", "pth_prefix": "a"}),
                       ("glob_search", {"pattern": "*", "bogus": 1})):
        res = mcp_server._handle_tool_call(1, {"name": name, "arguments": args})["result"]
        body = json.loads(res["content"][0]["text"])
        assert res["isError"] is True and body["error"] == "unknown_argument" and body["arguments"] == [
            next(k for k in args if k not in ("query", "pattern"))]
