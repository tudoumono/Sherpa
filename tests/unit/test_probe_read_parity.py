"""管理画面の本文確認は通常回答と同じ公開先で実際に本文を取得する。"""
from contextlib import contextmanager

import pytest
from test_legacy_excel_read import _book
from test_mcp_http_server import window, window_without_pool  # noqa: F401

from sherpa import connectivity, ops_search_checks, worlds
from sherpa.publication import answers, binding, state


@pytest.mark.slow
@pytest.mark.usefixtures("real_mcp_window")
def test_office_probe_uses_shared_originals_when_publication_busy(window_without_pool, monkeypatch, tmp_path):
    root = tmp_path / "folder"
    root.mkdir()
    rel = "example.xls"
    path = root / rel
    path.write_bytes(_book())
    monkeypatch.setenv("SHERPA_MCP_HTTP_PORT", str(window_without_pool))
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setattr(worlds, "world_dir", lambda w: root)
    monkeypatch.setattr(connectivity, "_mcp_world", lambda: "example")
    live = {"id": "probe", "slot": "A", "status": "ready"}
    monkeypatch.setattr(state, "read", lambda w: {"live": live})

    @contextmanager
    def busy(*a, **kw):
        raise binding.PublicationBusy(409, "busy")
        yield

    monkeypatch.setattr(binding, "_lock", busy)
    with answers.execution("example"):
        assert binding.child_env()["SHERPA_MCP_PUBLICATION"] == "originals-only"
    for data, status in [(_book(), "ok"), (b"broken", "ng"), (_book(), "ok")]:
        path.write_bytes(data)
        row, other = ops_search_checks.run(["tools_office", "tools_es"], False, "admin")
        assert row["status"] == status, row
        assert other["status"] == "incomplete"
        assert rel not in str(row)
        assert any("旧Excel" in s["label"] and "read_doc" in s["label"] for s in row["stages"])
