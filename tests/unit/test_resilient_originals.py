"""検索基盤の障害中と復旧後の原本アクセス。"""
import asyncio
import time
from contextlib import contextmanager

import pytest
from docx import Document

from sherpa import compare_docs, mcp_context, scope_sel, tool_dispatch, worlds
from sherpa.original_read import slides, word, xlsx
from sherpa.providers.codex.structured import _line_count
from sherpa.publication import answers, binding, manifest, middleware, sources, state
from sherpa.ingest import resolve_settings


@pytest.fixture
def root(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "source"
    root.mkdir()
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    for name in ("first", "last"):
        doc = Document()
        doc.add_paragraph(name)
        doc.save(root / (name + ".docx"))
    with worlds.pin_world_root("sample", root), resolve_settings.pinned("sample", settings={}):
        yield root


def test_read_compare_and_recover(root, monkeypatch):
    sig, files, access = manifest.scan("sample")
    record = dict(slot="A", id="one", status="ready", sig=sig, access=access)
    monkeypatch.setattr(state, "read", lambda w: {"live": record})
    busy = True

    @contextmanager
    def lock(*args, **kwargs):
        if busy:
            raise binding.PublicationBusy(409, "busy")
        yield

    monkeypatch.setattr(binding, "_lock", lock)
    with answers.execution("sample"):
        assert sources.direct_only("sample")
        env = {**binding.child_env(), "SHERPA_MCP_WORLD": "sample"}
    assert not sources.in_direct_mode()
    with mcp_context.use(mcp_context.McpContext(env)):
        assert sources.excluded("sample") is None
        assert sources.graph_excluded("sample") is None
        args = {"doc_id": "first.docx"}
        result = tool_dispatch.run_tool("read_doc", args, "sample", scope_sel.ALL)[0]
        assert result["read_source"] == "original"
        assert _line_count("first.docx", "sample", scope_sel.ALL) > 0
        assert _line_count("first.docx", "sample", []) is None
        pair = {"left_doc_id": "first.docx", "right_doc_id": "last.docx"}
        diff = compare_docs.compare("sample", pair, scope_paths=scope_sel.ALL)
        assert "first" in diff["diff"] and "last" in diff["diff"]
        assert "diff" not in compare_docs.compare("sample", pair, scope_paths=[])
    busy = False
    with answers.execution("sample"):
        assert binding.current("sample") == record
        assert sources.available("sample")
        assert binding.child_env()["SHERPA_MCP_PUBLICATION"] == "one"


def test_only_unchanged_file_can_use_derived(root, monkeypatch):
    sig, files, access = manifest.scan("sample")
    monkeypatch.setattr(state, "files", lambda *args: files)
    record = dict(slot="A", id="one", status="ready", sig=sig, access=access)
    rag = worlds.derived_rag_dir("sample")
    rag.mkdir(parents=True)
    for name in ("first", "last", "added"):
        (rag / (name + ".docx.rag.md")).write_text("stored")
    (root / "last.docx").write_bytes(b"bad")
    (root / "added.docx").write_bytes(b"new")
    with binding.select("sample", record), sources.checking("sample"):
        assert sources.derived_roots("sample") is None
        assert worlds.rag_md_path("sample", "first.docx").read_text() == "stored"
        assert worlds.rag_md_path("sample", "last.docx") is None
        assert worlds.rag_md_path("sample", "added.docx") is None


def test_only_original_routes_survive_publication_conflict(monkeypatch):
    def fail(stack):
        raise binding.PublicationBusy(409, "busy")

    monkeypatch.setattr(middleware, "_acquire", fail)
    calls = []

    async def app(scope, receive, send):
        calls.append(sources.direct_only("sample"))

    async def send(message):
        if "status" in message:
            calls.append(message["status"])

    for path in ("/documents/download", "/documents", "/scopes", "/admin/es/search", "/ext/v1/doc"):
        scope = dict(type="http", path=path, method="GET", query_string=b"world=sample")
        asyncio.run(middleware.PublicationMiddleware(app)(scope, None, send))
    assert calls == [True, True, True, 409, 409]


def test_original_comparison_does_not_claim_redacted_values_match(root):
    for name in ("first", "last"):
        doc = Document()
        doc.add_paragraph("password=example-" + name)
        doc.save(root / (name + ".docx"))
    pair = {"left_doc_id": "first.docx", "right_doc_id": "last.docx"}
    result = compare_docs.compare("sample", pair, scope_paths=scope_sel.ALL)
    assert not result["diff"]
    assert any("伏せ字" in line for line in result["notices"])


def test_reconciliation_recovers_after_cancellation(root):
    from threading import Event
    from sherpa.providers.codex import structured

    stop = Event()
    stop.set()
    row = dict(item="item", verdict="source_missing", spec_text="text", spec_ref="first.docx:1")
    out, meta = structured.verify_reconciliation([row], "sample", scope_sel.ALL, stop_event=stop)
    assert meta["unverified"] == 1 and out[0]["spec"] == {"text": ""}
    assert _line_count("first.docx", "sample", scope_sel.ALL) > 0


def test_direct_lists_skip_stale_ledger_and_etag(root, monkeypatch):
    from sherpa import doc_ledger, scope, store

    (root / "group").mkdir()
    (root / "group/source.py").write_text("sample")
    (root / ".env").write_text("dummy")
    monkeypatch.setattr(store, "count_and_list_documents", lambda *a, **kw: (1, [{"name": "old.py"}]))
    with sources.originals_only("sample"):
        assert scope.scope_tree_etag("sample") is None
        assert "group" in {row["path"] for row in scope.scope_tree("sample")["scopes"]}
        page, total = doc_ledger.public_documents_page("sample", limit=1)
        assert len(page) == 1 and total == 3
    assert not sources.in_direct_mode()


@pytest.mark.parametrize("engine", ["python", "auto"])
def test_partial_grep_and_recovery(root, monkeypatch, engine):
    from sherpa import grep_tool
    from sherpa.providers.codex import sandbox

    monkeypatch.setenv("SHERPA_USE_FIXTURES", "0")
    sig, files, access = manifest.scan("sample")
    monkeypatch.setattr(state, "files", lambda *args: files)
    record = dict(slot="A", id="one", status="ready", sig=sig, access=access)
    rag = worlds.derived_rag_dir("sample")
    rag.mkdir(parents=True)
    for name in ("first", "last", "added"):
        (rag / (name + ".docx.rag.md")).write_text("stored")
    (root / "last.docx").write_bytes(b"changed")
    (root / "added.docx").write_bytes(b"new")

    def matches(scope):
        return {h["doc_id"] for h in grep_tool.grep_search("stored", "sample", scope_paths=scope, engine=engine)}

    with binding.select("sample", record), sources.checking("sample"):
        assert matches(scope_sel.ALL) == {"first.docx"}
        assert not matches(["other"])
        assert sandbox._direct_read_roots("sample") == [str(root)]
    for name in ("last", "added"):
        (rag / (name + ".docx.rag.md")).write_text("updated")
    record["sig"], files, _ = manifest.scan("sample")
    with binding.select("sample", record), sources.checking("sample"):
        assert sources.available("sample")
        assert matches(scope_sel.ALL) == {"first.docx"}
        assert len(grep_tool.grep_search("updated", "sample", scope_paths=scope_sel.ALL, engine=engine)) == 2


def test_comparison_reports_failed_side_and_recovers(root):
    args = {"left_doc_id": "first.docx", "right_doc_id": "last.docx"}
    path = root / "last.docx"
    saved = path.read_bytes()
    path.write_bytes(b"broken")
    result = tool_dispatch.run_tool("compare_documents", args, "sample", scope_sel.ALL)[0]
    assert result["error_code"] == "document_format" and "右側" in result["reason"]
    assert "diff" not in result
    path.write_bytes(saved)
    assert "last" in tool_dispatch.run_tool("compare_documents", args, "sample", scope_sel.ALL)[0]["diff"]


def test_candidate_ledger_failure_uses_originals_with_notice(root, monkeypatch):
    from contextlib import nullcontext
    from sherpa import store

    def offline(*args):
        raise ConnectionError("private-details")

    (root / "target").mkdir()
    (root / "target" / "similar.docx").write_bytes((root / "last.docx").read_bytes())
    monkeypatch.setattr(store, "world_swap_lock_shared", lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(store, "read_ledger_for_listing", offline)
    args = {"source_doc_id": "from/similar2.docx", "target_generation": "target"}
    result = compare_docs.compare("sample", args, scope_paths=scope_sel.ALL)
    assert result["candidates"] == ["target/similar.docx"]
    assert "原本" in result["ledger_notice"] and "private-details" not in str(result)


def test_run_tool_forwards_deadline_to_documents_for_for_list_docs(monkeypatch):
    from sherpa import doc_ledger as DL

    captured = {}

    def _spy(world, **kw):
        captured.update(kw)
        return []

    monkeypatch.setattr(DL, "documents_for", _spy)
    deadline = time.monotonic() + 60
    tool_dispatch.run_tool("list_docs", {}, "v1", scope_sel.ALL, deadline=deadline)
    assert captured.get("deadline") == deadline


@pytest.mark.parametrize("error, code", [
    (ImportError, "reader_missing"), (TimeoutError, "tool_deadline_exceeded"),
    (TypeError, "reader_failed"), (ValueError, "read_unknown"),
])
def test_original_reader_errors_are_safe_and_never_assume_corruption(root, monkeypatch, error, code):
    def fail(*args, **kwargs):
        raise error("private-details")

    monkeypatch.setattr("lxml.etree.iterparse", fail)
    with sources.originals_only("sample"):
        for tool in ("doc_outline", "read_doc"):
            result, docs, *_ = tool_dispatch.run_tool(tool, {"doc_id": "first.docx"}, "sample", scope_sel.ALL)
            assert not docs and "private-details" not in str(result)
            assert result["error_code"] == code


@pytest.mark.parametrize("ext", ["xlsx", "pdf"])
def test_original_text_over_limit_is_not_an_unknown_failure(root, monkeypatch, ext):
    from test_doc_readers import _xlsx_with_cells
    from test_pdf_chunking import _pdf

    path = root / f"sample.{ext}"
    if ext == "xlsx":
        _xlsx_with_cells(path, {"A1": "content"})
    else:
        _pdf(path, [[(10, 20, 10, "content")]])
    monkeypatch.setattr("sherpa.original_read.xlsx._XLSX_TOTAL_CHARS_MAX", 3)
    with sources.originals_only("sample"):
        result, docs, *_ = tool_dispatch.run_tool("read_doc", {"doc_id": path.name}, "sample", scope_sel.ALL)
    assert result["error_code"] == "document_limit" and not docs


@pytest.mark.parametrize("name, reader", [
    ("broken.xlsx", xlsx.xlsx_sheets),
    ("broken.docx", word.docx_paragraphs),
    ("broken.pptx", slides.pptx_slides),
])
def test_broken_office_file_returns_error(tmp_path, name, reader):
    path = tmp_path / name
    path.write_bytes(b"not an office zip")
    with path.open("rb") as source:
        assert reader(source)["error_code"] == "document_format"
