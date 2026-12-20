"""PDF のページの縮小一覧を返す道具（pdf_thumbnails）。並び・番号・キャッシュと片付け・上限・入口の確かめ。DB/ES/Neo4j 不要。"""
from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from sherpa import scope_sel

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sherpa import agentic_search, image_input, mcp_server, path_rules, store  # noqa: E402
from sherpa import pdf_page_image as P  # noqa: E402
from sherpa import tool_dispatch as TD  # noqa: E402
from sherpa import worlds as worlds_mod  # noqa: E402
from tests._scan_pdf import book_pdf  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("upstream_only_registry")]

DENIED = {"error": "doc_id が無効、または読み取り対象外です"}
GAP, BAND, BACK = P.SHEET_GAP, P.SHEET_BAND, P._SHEET_BACKGROUND


@pytest.fixture()
def env(monkeypatch, tmp_path):
    world = "thumb"
    wd = tmp_path / "kb" / world
    wd.mkdir(parents=True)
    rag = tmp_path / "derived" / world / "rag"
    rag.mkdir(parents=True)
    monkeypatch.setenv("SHERPA_KB_DIR", str(tmp_path / "kb"))
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setenv(path_rules.ENV_KEY, json.dumps({world: []}))
    monkeypatch.delenv("SHERPA_USE_FIXTURES", raising=False)
    for name in ("SHERPA_MCP_WORLD", "SHERPA_MCP_WORLD_ROOT", "SHERPA_PDF_THUMBNAILS_PAGES",
                 "SHERPA_PDF_THUMBNAILS_CELL_WIDTH", "SHERPA_MCP_IMAGE_INPUT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(store, "get_world", lambda world_id: None)
    monkeypatch.setattr(store, "get_world_root", lambda world_id: None)
    monkeypatch.setattr(worlds_mod, "world_dir", lambda w: wd)
    return type("Env", (), {"world": world, "wd": wd, "rag": rag, "tmp": tmp_path})


def _run(env, args: dict, scope=scope_sel.ALL, **kw):
    return TD.run_tool("pdf_thumbnails", args, env.world, scope, **kw)


def _call(env, args: dict, scope=scope_sel.ALL, **kw) -> dict:
    return _run(env, args, scope, **kw)[0]


def _decode(path: str) -> tuple[int, int, list[bytes]]:
    """この道具が書く PNG（RGB 8bit・フィルタ 0）を行ごとの RGB バイト列へ戻す。"""
    raw = Path(path).read_bytes()
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    pos, idat, w, h = 8, b"", 0, 0
    while pos < len(raw):
        ln, typ = struct.unpack(">I4s", raw[pos:pos + 8])
        body = raw[pos + 8:pos + 8 + ln]
        if typ == b"IHDR":
            w, h = struct.unpack(">II", body[:8])
        elif typ == b"IDAT":
            idat += body
        pos += 12 + ln
    data = zlib.decompress(idat)
    row = 1 + w * 3
    return w, h, [data[y * row + 1:(y + 1) * row] for y in range(h)]


def _cell_origin(r: dict, col: int, row: int) -> tuple[int, int]:
    cell_w, cell_h = r["layout"]["cell"]
    return GAP + (col - 1) * (cell_w + GAP), GAP + (row - 1) * (BAND + cell_h + GAP)


def _band(rows: list[bytes], x: int, y: int, width: int) -> list[bytes]:
    return [rows[y + dy][x * 3:(x + width) * 3] for dy in range(BAND)]


def _expected_band(number: int, width: int) -> list[bytes]:
    canvas = bytearray([BACK]) * (width * 3 * BAND)
    P._draw_number(canvas, width * 3, BAND, 2, (BAND - 7 * P._DIGIT_SCALE) // 2, number)
    return [bytes(canvas[dy * width * 3:(dy + 1) * width * 3]) for dy in range(BAND)]


def test_pages_are_laid_out_in_page_order_with_their_numbers_above(env, monkeypatch):
    monkeypatch.setenv("SHERPA_PDF_THUMBNAILS_CELL_WIDTH", "120")
    book_pdf(env.wd / "d" / "a.pdf", 30, fill=True, size=(210, 297))
    (env.rag / "d").mkdir()
    r, docs, cites, cards = _run(env, {"doc_id": "d/a.pdf", "pages": "24,13-23"})
    assert list(r) == ["doc_id", "total_pages", "pages", "path", "width", "height", "layout", "cells", "cache",
                       "size_bytes", "next", "pages_remaining", "next_pages"]
    assert (r["doc_id"], r["total_pages"], r["pages"], r["cache"]) == ("d/a.pdf", 30, list(range(13, 25)), "miss")
    assert r["layout"] == {"cols": 4, "rows": 3, "cell": [120, 170]} and (r["pages_remaining"], r["next_pages"]) == (6, "25-30")
    assert r["cells"][0] == {"page": 13, "col": 1, "row": 1} and r["cells"][5] == {"page": 18, "col": 2, "row": 2}
    assert r["cells"][-1] == {"page": 24, "col": 4, "row": 3} and len(r["cells"]) == 12
    assert "truncated" not in r and "view_image" in r["next"]
    assert docs == {"d/a.pdf"} and cites == [] and cards == []
    w, h, rows = _decode(r["path"])
    assert (w, h) == (r["width"], r["height"]) == (4 * 120 + 5 * GAP, 3 * (BAND + 170) + 4 * GAP)
    for cell in r["cells"]:
        x, y = _cell_origin(r, cell["col"], cell["row"])
        assert rows[y + BAND + 85][(x + 60) * 3] == cell["page"] * 8, cell   # コマの真ん中は、そのページの濃さ
        assert _band(rows, x, y, 120) == _expected_band(cell["page"], 120), cell
    assert rows[2][6] == BACK and rows[h - 2][(w - 2) * 3] == BACK
    assert Path(r["path"]).parent == env.rag / "d" / "a.pdf.pages" and P._NAME_RE.match(Path(r["path"]).name)
    assert sorted(p.name for p in (env.wd / "d").iterdir()) == ["a.pdf"]   # 資料フォルダには書かない


def test_default_is_the_first_pages_and_the_counts_follow_the_settings(env, monkeypatch):
    book_pdf(env.wd / "a.pdf", 7, fill=True, size=(400, 200))   # 横長のページはコマの中に収める
    monkeypatch.setenv("SHERPA_PDF_THUMBNAILS_PAGES", "4")
    monkeypatch.setenv("SHERPA_PDF_THUMBNAILS_CELL_WIDTH", "200")
    r = _call(env, {"doc_id": "a.pdf"})
    assert (r["pages"], r["pages_remaining"], r["next_pages"]) == ([1, 2, 3, 4], 3, "5-7")
    assert r["layout"] == {"cols": 4, "rows": 1, "cell": [200, 283]}
    _w, _h, rows = _decode(r["path"])
    x, y = _cell_origin(r, 2, 1)
    assert rows[y + BAND + 141][(x + 100) * 3] == 16 and rows[y + BAND + 20][(x + 100) * 3] == BACK
    capped = _call(env, {"doc_id": "a.pdf", "pages": "2-7,9,x"})
    assert (capped["pages"], capped["pages_capped"], capped["pages_ignored"]) == ([2, 3, 4, 5], 4, ["9", "x"])
    assert (capped["pages_remaining"], capped["next_pages"]) == (2, "6-7")
    last = _call(env, {"doc_id": "a.pdf", "pages": "6-7"})
    assert last["layout"]["cols"] == 2 and "pages_remaining" not in last and "next_pages" not in last
    assert _call(env, {"doc_id": "a.pdf", "pages": "8-9"}) == {"error": "ページ指定が不正または範囲外です（総ページ数 7）",
                                                               "pages_ignored": ["8-9"]}
    monkeypatch.setenv("SHERPA_PDF_THUMBNAILS_PAGES", "99")   # 幅（4〜24）の外は既定の 12
    assert _call(env, {"doc_id": "a.pdf"})["pages"] == [1, 2, 3, 4, 5, 6, 7]


def test_layout_stays_inside_the_image_limits():
    assert P.sheet_layout(12, 400) == {"cols": 4, "rows": 3, "cell": [400, 566], "width": 1640, "height": 1802,
                                       "downscaled": False}
    for count in range(1, P.SHEET_PAGES_MAX + 1):
        for cell_w in (P.SHEET_CELL_WIDTH_MIN, P.SHEET_CELL_WIDTH_DEFAULT, P.SHEET_CELL_WIDTH_MAX):
            lay = P.sheet_layout(count, cell_w)
            assert max(lay["width"], lay["height"]) <= P.MAX_SIDE and lay["width"] * lay["height"] <= P.MAX_PIXELS
            assert lay["cols"] * lay["rows"] >= count and lay["downscaled"] is (lay["cell"][0] < cell_w)
    assert P.sheet_layout(P.SHEET_PAGES_MAX, P.SHEET_CELL_WIDTH_DEFAULT)["downscaled"] is False
    assert P.sheet_layout(P.SHEET_PAGES_MAX, P.SHEET_CELL_WIDTH_MAX)["downscaled"] is True


def test_same_layout_hits_the_cache_and_a_changed_original_drops_the_old_sheet(env):
    book_pdf(env.wd / "a.pdf", 5, fill=True)
    first = _call(env, {"doc_id": "a.pdf"})
    mtime = os.stat(first["path"]).st_mtime_ns
    again = _call(env, {"doc_id": "a.pdf", "pages": "1-5"})
    assert (first["cache"], again["cache"]) == ("miss", "hit") and os.stat(again["path"]).st_mtime_ns == mtime
    assert {k: v for k, v in again.items() if k != "cache"} == {k: v for k, v in first.items() if k != "cache"}
    other = _call(env, {"doc_id": "a.pdf", "pages": "1-4"})
    assert other["cache"] == "miss" and other["path"] != first["path"]
    book_pdf(env.wd / "a.pdf", 6, fill=True)   # 原本の差し替え
    new = _call(env, {"doc_id": "a.pdf", "pages": "1-5"})
    assert new["cache"] == "miss" and new["total_pages"] == 6 and new["path"] != first["path"]
    assert [p.name for p in (env.rag / "a.pdf.pages").iterdir()] == [Path(new["path"]).name]


def test_sheets_share_the_keep_limit_with_page_images(env, monkeypatch):
    book_pdf(env.wd / "a.pdf", 6, fill=True)
    monkeypatch.setattr(P, "CACHE_KEEP_MAX", 2)
    page = TD.run_tool("pdf_page_image", {"doc_id": "a.pdf", "page": 1, "dpi": 36}, env.world, scope_sel.ALL)[0]
    sheets = [_call(env, {"doc_id": "a.pdf", "pages": spec}) for spec in ("1-2", "3-4")]
    names = sorted(p.name for p in (env.rag / "a.pdf.pages").iterdir())
    assert names == sorted(Path(s["path"]).name for s in sheets) and Path(page["path"]).name not in names


def test_timeout_and_too_large_are_explicit_errors_and_leave_no_temp_file(env, monkeypatch):
    book_pdf(env.wd / "a.pdf", 3)
    monkeypatch.setattr(P, "MAX_PNG_BYTES", 100)
    r = _call(env, {"doc_id": "a.pdf"})
    assert r["error_code"] == "pdf_thumbnails_too_large" and "pages" in r["error"] and "path" not in r

    def boom(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(P.subprocess, "run", boom)
    r, docs, _c, _k = _run(env, {"doc_id": "a.pdf"})
    assert r["error_code"] == "pdf_thumbnails_render_timeout" and docs == set()
    assert list((env.rag / "a.pdf.pages").iterdir()) == []


def test_broken_pdf_missing_derived_area_and_size_limit_are_explicit_errors(env, monkeypatch):
    (env.wd / "broken.pdf").write_bytes(b"%PDF-1.4\nnot a pdf")
    assert _call(env, {"doc_id": "broken.pdf"})["error_code"] == "pdf_thumbnails_open_failed"
    book_pdf(env.wd / "d" / "a.pdf", 2)
    r = _call(env, {"doc_id": "d/a.pdf"})   # 取り込み前（途中の階層が派生領域に無い）は作らずエラー
    assert r["error_code"] == "pdf_thumbnails_derived_missing" and not (env.rag / "d").exists()
    monkeypatch.setenv("SHERPA_DOC_READ_MAX_BYTES", "100")
    assert _call(env, {"doc_id": "d/a.pdf"}) == {"error": "大きすぎて開けません（サイズ）"}


def test_guards_are_those_of_the_page_image_and_nothing_is_read_or_drawn_before_them(env, monkeypatch):
    from sherpa import grep_tool
    from sherpa.original_read import pdf_outline
    book_pdf(env.wd / "4期" / "a.pdf", 2)
    (env.rag / "4期").mkdir()
    book_pdf(env.wd / "5期" / "b.pdf", 2)
    (env.rag / "5期").mkdir()
    book_pdf(env.wd / "credentials.pdf", 2)
    outside = env.tmp / "outside.pdf"
    book_pdf(outside, 2)
    (env.wd / "link.pdf").symlink_to(outside)
    (env.wd / "linkdir").symlink_to(env.tmp)
    (env.wd / "note.txt").write_text("x")
    touched = []
    real_count, real_sheet = pdf_outline.pdf_page_count, P.render_sheet
    monkeypatch.setattr(pdf_outline, "pdf_page_count", lambda f: touched.append("count") or real_count(f))
    monkeypatch.setattr(P, "render_sheet", lambda f, **kw: touched.append("sheet") or real_sheet(f, **kw))
    for bad in ("../outside.pdf", "4期/../../outside.pdf", str(outside), "credentials.pdf", "link.pdf",
                "linkdir/outside.pdf", "note.txt", "", "4期\\a.pdf"):
        assert _call(env, {"doc_id": bad}) == DENIED, bad
    missing = _call(env, {"doc_id": "missing.pdf"})  # 無い資料の一覧は台帳の行からだけ作る（台帳の無いこの資料フォルダでは付かない）
    assert missing == DENIED
    assert _call(env, {"doc_id": "5期/b.pdf"}, scope=["4期"]) == DENIED
    assert _call(env, {"doc_id": "4期/a.pdf"}, layer="code") == {"error": "探す対象がソースに限定されています"}
    with pytest.raises(grep_tool.GrepDeadlineExceeded):
        _call(env, {"doc_id": "4期/a.pdf"}, deadline=1.0)
    monkeypatch.setenv(path_rules.ENV_KEY, json.dumps({env.world: [{"path": "5期", "kind": "exclude"}]}))
    assert _call(env, {"doc_id": "5期/b.pdf"}) == path_rules.excluded_result()
    assert touched == [] and sorted(p.name for p in env.rag.rglob("*")) == ["4期", "5期"]
    assert "error" not in _call(env, {"doc_id": "4期/a.pdf"}, scope=["4期"]) and touched == ["count", "sheet"]


def test_without_image_input_the_result_does_not_tell_to_open_the_image(env, monkeypatch):
    book_pdf(env.wd / "a.pdf", 2)
    monkeypatch.setenv(image_input.MCP_ENV, "0")
    result, docs, *_ = _run(env, {"doc_id": "a.pdf"})
    assert result["error_code"] == "image_input_disabled" and "view_image" not in result["next"]
    assert "path" not in result and not docs and not list(env.rag.iterdir())


@pytest.mark.parametrize("env_vars", [{}, {"SHERPA_MCP_LAYER": "docs"}, {"SHERPA_MCP_TOOLSET": "plan"},
                                      {"SHERPA_MCP_TOOLSET": "plain"}, {"SHERPA_MCP_IMAGE_INPUT": "0"}])
def test_tool_is_listed_with_the_pdf_readers_and_has_its_description_and_schema(monkeypatch, env_vars, all_reader_kinds):
    monkeypatch.setenv("SHERPA_MCP_WORLD", "v1")
    for name in ("SHERPA_MCP_SCOPE", "SHERPA_MCP_LAYER", "SHERPA_MCP_TOOLSET", "SHERPA_MCP_IMAGE_INPUT"):
        monkeypatch.delenv(name, raising=False)
    for key, value in env_vars.items():
        monkeypatch.setenv(key, value)
    assert ("pdf_thumbnails" in {d["name"] for d in mcp_server._tool_defs()}) is (env_vars not in ({"SHERPA_MCP_TOOLSET": "plain"}, {"SHERPA_MCP_IMAGE_INPUT": "0"},))
    assert agentic_search._PARAMS_PDF_THUMBNAILS["required"] == ["doc_id"]
    assert set(agentic_search._PARAMS_PDF_THUMBNAILS["properties"]) == {"doc_id", "pages"}
    assert "next_pages" in agentic_search._DESC_PDF_THUMBNAILS and "view_image" in agentic_search._DESC_PDF_THUMBNAILS
