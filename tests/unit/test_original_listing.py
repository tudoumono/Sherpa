"""原本限定の一覧で部分不達・ルート不達・復旧を区別する。"""
import json
import os
from contextlib import nullcontext
from pathlib import Path

import pytest
from fastapi import HTTPException, Response

from sherpa import compare_docs, folder_tree, path_rules, scope, scope_sel, store, worlds
from sherpa.ingest import resolve_settings
from sherpa.parts.read import listing
from sherpa.publication import sources
from sherpa.routers import documents, impact


@pytest.fixture
def root(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "source"
    root.mkdir()
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setattr(store, "world_swap_lock_shared", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(store, "get_world", lambda w: None)
    monkeypatch.setattr(path_rules, "rules_for", lambda w: path_rules.EMPTY)
    for router in (documents, impact):
        monkeypatch.setattr(router, "_current_user", lambda request: "user")
        monkeypatch.setattr(router, "_resolve_world", lambda w: w)
    for name in ("good", "other"):
        (root / name).mkdir()
        (root / name / "source.py").write_text("sample")
    with worlds.pin_world_root("sample", root), resolve_settings.pinned("sample", settings={}), sources.originals_only("sample"):
        yield root


def _tools():
    for tool in (listing.list_docs, listing.glob_search):
        yield tool({"pattern": "*.py"}, "sample", scope_sel.ALL, None, None, path_rules.EMPTY)


def _tree():
    return folder_tree.build("sample", {}, scope_paths=scope_sel.ALL)


def _compare():
    args = {"source_doc_id": "other/sources.py", "target_generation": "good"}
    return compare_docs.compare("sample", args, scope_paths=scope_sel.ALL)


def test_partial_and_recovery(root, monkeypatch):
    scandir = os.scandir
    blocked = root / "other"

    def scan(path):
        if Path(path) == blocked:
            raise PermissionError
        return scandir(path)

    monkeypatch.setattr(os, "scandir", scan)
    assert scope.valid_scope_paths("sample", ["good"])
    assert not scope.valid_scope_paths("sample", ["other"])
    with pytest.raises(PermissionError):
        scope.valid_scope_paths("sample", ["good"], strict=True)
    response = Response()
    tree = impact.scopes(None, response, "sample")
    assert [item["path"] for item in tree["scopes"]] == ["good"]
    page = documents.documents_list(None, "sample", 1, 0)
    assert json.loads(page.body)["total"] == 1
    assert page.headers["X-Sherpa-Originals-Incomplete"] == response.headers["X-Sherpa-Originals-Incomplete"] == "true"
    for result, refs in _tools():
        assert result["walk_incomplete"] and "未確認" in result["walk_notice"]
        assert refs == {"good/source.py"}
    folders, candidates = _tree(), _compare()
    assert folders["walk_incomplete"] and folders["count"] == 1
    assert candidates["walk_incomplete"] and candidates["candidates"] == ["good/source.py"]
    blocked = None
    assert "walk_incomplete" not in _tree() and "walk_incomplete" not in _compare()
    assert documents.documents_list(None, "sample", 1, 0)["total"] == 2
    assert scope.valid_scope_paths("sample", ["other"])
    for result, refs in _tools():
        assert "walk_incomplete" not in result and len(refs) == 2


def test_single_file_unavailable_at_root(root, monkeypatch):
    hidden = root / "other.py"
    hidden.write_text("sample")
    lstat = os.lstat

    def fail_file(path, **kwargs):
        if path == hidden:
            raise PermissionError
        return lstat(path, **kwargs)

    monkeypatch.setattr(os, "lstat", fail_file)
    for result, refs in _tools():
        assert result["walk_incomplete"] and len(refs) == 2


@pytest.mark.parametrize("missing", [True, False])
def test_root_unavailable(root, monkeypatch, missing):
    if missing:
        root.rename(root.with_name("away"))
    else:
        def denied(path):
            raise PermissionError
        monkeypatch.setattr(os, "scandir", denied)
    for result, refs in _tools():
        assert result["error"] == "originals_unavailable" and not refs
        assert "count" not in result
    for result in (_tree(), _compare()):
        assert result["error"] == "originals_unavailable"
        assert "count" not in result and "candidates" not in result
    with pytest.raises(HTTPException) as docs:
        documents.documents_list(None, "sample", 1, 0)
    with pytest.raises(HTTPException) as tree:
        impact.scopes(None, Response(), "sample")
    assert docs.value.status_code == tree.value.status_code == 503


def test_candidate_lookup_denied_then_recovers(root, monkeypatch):
    lstat = os.lstat

    def fail_file(path, **kwargs):
        if path == root / "good" / "sources.py":
            raise PermissionError
        return lstat(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", fail_file)
        failed = _compare()
        assert failed["error_code"] == "candidate_search_failed" and "candidates" not in failed
    assert _compare()["candidates"] == ["good/source.py"]
    (root / "good/source.py").unlink()
    assert _compare()["candidates"] == []
