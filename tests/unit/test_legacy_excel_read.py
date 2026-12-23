"""旧 Excel の原本読取を BIFF8 のレコード列で確かめる。"""
import io
import time
from struct import pack

import pytest

from sherpa.original_read.legacy_excel import lines


def _record(code, data=b""):
    return pack("<HH", code, len(data)) + data


def _bof(kind):
    return _record(0x809, pack("<4HII", 0x600, kind, 3515, 1996, 0, 6))


def _sheet(name, offset, hidden):
    return _record(0x85, pack("<IBBBB", offset, hidden, 0, len(name), 0) + name)


def _book(extra=b""):
    eof = _record(0x0A)
    header = _bof(5) + _record(0xE0, bytes(20))
    offset = len(header + _sheet(b"Data", 0, 0) + _sheet(b"Other", 0, 1) + eof)
    visible = (
        _bof(0x10)
        + _record(0x7D, pack("<6H", 1, 1, 1024, 0, 1, 0))
        + _record(0x208, pack("<6HI", 3, 0, 1, 255, 0, 0, 32))
        + _record(0x204, pack("<4HB", 0, 0, 0, 3, 1) + "例\n文".encode("utf-16le"))
        + (extra or _record(0x203, pack("<3Hd", 0, 1, 0, 999)))
        + _record(0x203, pack("<3Hd", 2, 26, 0, 12.5))
        + _record(0x203, pack("<3Hd", 3, 0, 0, 999))
        + eof
    )
    hidden = _bof(0x10) + _record(0x203, pack("<3Hd", 0, 0, 0, 999)) + eof
    return header + _sheet(b"Data", offset, 0) + _sheet(b"Other", offset + len(visible), 1) + eof + visible + hidden


def test_visible_cells_only():
    f = io.BytesIO(_book())
    assert list(lines(f, time.monotonic() + 5)) == ["# Data", "Data 1行 A1=例 文", "Data 3行 AA3=12.5"]
    assert not f.closed


def test_incomplete_workbook_does_not_return_partial_data():
    with pytest.raises(ValueError):
        next(lines(io.BytesIO(_book()[:-4]), time.monotonic() + 5))


def test_deadline():
    with pytest.raises(TimeoutError):
        next(lines(io.BytesIO(_book()), time.monotonic() - 1))


def test_read_tools_without_publication_metadata(tmp_path, monkeypatch):
    from sherpa import scope_sel, tool_dispatch, worlds
    from sherpa.publication import binding, sources

    monkeypatch.setattr(worlds, "world_dir", lambda w: tmp_path)
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    rel = "sample.xls"
    (tmp_path / rel).write_bytes(_book())
    with sources.originals_only("sample"):
        result = tool_dispatch.run_tool("list_docs", {}, "sample", scope_sel.ALL)[0]
        doc_id = next(d["rel_path"] for d in result["docs"] if d["rel_path"] == rel)
        result = tool_dispatch.run_tool("read_doc", {"doc_id": doc_id}, "sample", scope_sel.ALL)[0]
        assert result["read_source"] == "original" and result["text"]
    with binding.select("sample", {"slot": "A", "status": "ready"}), sources.checking("sample"):
        for tool in ("read_doc", "read_around", "doc_outline"):
            result, docs, *_ = tool_dispatch.run_tool(tool, {"doc_id": rel, "line": 2}, "sample", scope_sel.ALL)
            assert docs == {rel} and result["read_source"] == "original"
            if tool != "doc_outline":
                assert "A1=例 文" in result["text"]


def test_key_start_in_hidden_cell():
    def text(row, col, value):
        return _record(0x204, pack("<4HB", row, col, 0, len(value), 1) + value.encode("utf-16le"))

    data = _book(text(0, 1, "-----BEGIN PRIVATE KEY-----") + text(1, 0, "hidden-body"))
    assert "hidden-body" not in "".join(lines(io.BytesIO(data), time.monotonic() + 5))


def test_encrypted_book_and_reader_failure_are_distinct(tmp_path, monkeypatch):
    from sherpa import scope_sel, tool_dispatch, worlds
    from sherpa.publication import sources

    root = tmp_path.resolve()
    path = root / "sample.xls"
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    with worlds.pin_world_root("sample", root), sources.originals_only("sample"):
        def read():
            result, docs, *_ = tool_dispatch.run_tool("read_doc", {"doc_id": path.name}, "sample", scope_sel.ALL)
            assert not docs and "private-details" not in str(result)
            return result["error_code"]

        path.write_bytes(_bof(5) + _record(0x2F, bytes(6)))
        assert read() == "document_protected"
        path.write_bytes(_book())
        monkeypatch.setattr("sys.executable", str(root / "private-details"))
        assert read() == "reader_failed"
