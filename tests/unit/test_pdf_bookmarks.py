"""PDF のしおりを返す道具（pdf_bookmarks）。PDF に書かれた順のまま返す・無いときは無いと返す・入口の確かめは原本を読む道具と同じ。DB/ES/Neo4j 不要。"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from sherpa import scope_sel

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sherpa import agentic_search, mcp_server, path_rules, store  # noqa: E402
from sherpa import tool_dispatch as TD  # noqa: E402
from sherpa import worlds as worlds_mod  # noqa: E402
from sherpa.original_read import pdf_outline  # noqa: E402
from sherpa.parts.read.kb_tools import base as kb_base  # noqa: E402
from tests._scan_pdf import book_pdf  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("upstream_only_registry")]

DENIED = {"error": "doc_id が無効、または読み取り対象外です"}
OUTLINE = [
    {"title": "第1章 概要", "page": 1, "kids": [
        {"title": "1.1 目的", "page": 2, "action": True},
        {"title": "1.2 行き先なし"},
        {"title": "1.3 範囲", "page": 3, "kids": [{"title": "1.3.1 細目", "page": 3}]}]},
    {"title": "付録", "page": 6, "action": True},
    {"title": "第2章 手順", "page": 4},   # 木の順のまま返す（ページの順に並べ替えない）
]
FLAT = [(1, "第1章 概要", 1), (2, "1.1 目的", 2), (2, "1.2 行き先なし", None), (2, "1.3 範囲", 3), (3, "1.3.1 細目", 3),
        (1, "付録", 6), (1, "第2章 手順", 4)]


@pytest.fixture()
def env(monkeypatch, tmp_path):
    world = "bmk"
    wd = tmp_path / "kb" / world
    wd.mkdir(parents=True)
    monkeypatch.setenv("SHERPA_KB_DIR", str(tmp_path / "kb"))
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setenv(path_rules.ENV_KEY, json.dumps({world: []}))
    monkeypatch.delenv("SHERPA_USE_FIXTURES", raising=False)
    for name in ("SHERPA_MCP_WORLD", "SHERPA_MCP_WORLD_ROOT", "SHERPA_PDF_BOOKMARKS_MAX"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(store, "get_world", lambda world_id: None)
    monkeypatch.setattr(store, "get_world_root", lambda world_id: None)
    monkeypatch.setattr(worlds_mod, "world_dir", lambda w: wd)
    return type("Env", (), {"world": world, "wd": wd, "tmp": tmp_path})


def _run(env, args: dict, scope=scope_sel.ALL, **kw):
    return TD.run_tool("pdf_bookmarks", args, env.world, scope, **kw)


def _call(env, args: dict, scope=scope_sel.ALL, **kw) -> dict:
    return _run(env, args, scope, **kw)[0]


def _flat(result: dict) -> list[tuple]:
    return [(b["level"], b["title"], b["page"]) for b in result["bookmarks"]]


def test_bookmarks_come_back_in_the_order_of_the_pdf_with_levels_and_pages(env):
    book_pdf(env.wd / "d" / "a.pdf", 6, outline=OUTLINE)
    r, docs, cites, cards = _run(env, {"doc_id": "d/a.pdf"})
    assert list(r) == ["doc_id", "total_pages", "has_bookmarks", "count", "bookmarks", "truncated"]
    assert (r["doc_id"], r["total_pages"], r["has_bookmarks"], r["count"], r["truncated"]) == ("d/a.pdf", 6, True, 7, False)
    assert _flat(r) == FLAT   # 行き先がアクションの形でもページが取れる・行き先が無いものは落とさず null
    assert docs == {"d/a.pdf"} and cites == [] and cards == []
    assert not (env.tmp / "derived").exists()   # 派生領域にも資料フォルダにも何も書かない
    assert sorted(p.name for p in (env.wd / "d").iterdir()) == ["a.pdf"]


def test_only_a_destination_inside_this_pdf_gets_a_page(env):
    """別のファイルへ飛ぶしおり・URI のしおりは、この PDF のページとして返さない（しおりそのものは落とさない）。"""
    book_pdf(env.wd / "a.pdf", 5, outline=[
        {"title": "直接の行き先", "page": 3},
        {"title": "この PDF の中へのアクション", "page": 4, "action": True},
        {"title": "別のファイル（番号）", "extra": "/A << /S /GoToR /F (other.pdf) /D [3 /Fit] >>",
         "kids": [{"title": "子", "page": 5}]},
        {"title": "別のファイル（名前）", "extra": "/A << /S /GoToR /F (other.pdf) /D (chapter1) >>"},
        {"title": "URI", "extra": "/A << /S /URI /URI (http://example.invalid/) >>"},
        {"title": "起動", "extra": "/A << /S /Launch /F (other.pdf) >>"},
    ])
    r = _call(env, {"doc_id": "a.pdf"})
    assert _flat(r) == [(1, "直接の行き先", 3), (1, "この PDF の中へのアクション", 4), (1, "別のファイル（番号）", None),
                        (2, "子", 5), (1, "別のファイル（名前）", None), (1, "URI", None), (1, "起動", None)]
    assert r["count"] == 7 and r["truncated"] is False


def test_pdf_without_bookmarks_says_so_and_is_not_a_failure(env):
    book_pdf(env.wd / "a.pdf", 3)
    r, docs, _c, _k = _run(env, {"doc_id": "a.pdf"})
    assert r == {"doc_id": "a.pdf", "total_pages": 3, "has_bookmarks": False, "count": 0, "bookmarks": [],
                 "notice": "この PDF にしおり（目次の情報）はありません。"}
    assert docs == {"a.pdf"}


def test_count_limit_pages_through_with_offset_and_bad_offset_is_rejected(env, monkeypatch):
    book_pdf(env.wd / "a.pdf", 30, outline=[{"title": f"項目 {i}", "page": i} for i in range(1, 26)])
    monkeypatch.setenv("SHERPA_PDF_BOOKMARKS_MAX", "10")
    first = _call(env, {"doc_id": "a.pdf"})
    assert (first["count"], len(first["bookmarks"]), first["truncated"], first["next_offset"]) == (25, 10, True, 10)
    assert "offset" not in first
    second = _call(env, {"doc_id": "a.pdf", "offset": "10"})
    last = _call(env, {"doc_id": "a.pdf", "offset": second["next_offset"]})
    assert (second["offset"], second["next_offset"], last["offset"], last["truncated"]) == (10, 20, 20, False)
    assert "next_offset" not in last
    assert [b["page"] for r in (first, second, last) for b in r["bookmarks"]] == list(range(1, 26))
    beyond = _call(env, {"doc_id": "a.pdf", "offset": 99})
    assert (beyond["count"], beyond["bookmarks"], beyond["truncated"]) == (25, [], False)
    for bad in (-1, "x", True, 1.5, [1]):
        assert _call(env, {"doc_id": "a.pdf", "offset": bad})["error_code"] == "read_invalid_args", bad
    monkeypatch.setenv("SHERPA_PDF_BOOKMARKS_MAX", "5")   # 幅（10〜2,000）の外は既定に戻す
    assert len(_call(env, {"doc_id": "a.pdf"})["bookmarks"]) == 25


def test_scan_stops_at_the_counting_limit(env, monkeypatch):
    book_pdf(env.wd / "a.pdf", 2, outline=[{"title": f"t{i}", "page": 1} for i in range(40)])
    monkeypatch.setattr(pdf_outline, "_BOOKMARKS_SCAN_MAX", 30)
    monkeypatch.setenv("SHERPA_PDF_BOOKMARKS_MAX", "20")
    first = _call(env, {"doc_id": "a.pdf"})
    assert (first["count"], first["count_capped"], first["truncated"], first["next_offset"]) == (30, True, True, 20)
    rest = _call(env, {"doc_id": "a.pdf", "offset": 20})
    assert len(rest["bookmarks"]) == 10 and rest["truncated"] is True and "next_offset" not in rest


def _nested(depth: int) -> list[dict]:
    node = {"title": f"L{depth}", "page": 1}
    for level in range(depth - 1, 0, -1):
        node = {"title": f"L{level}", "page": 1, "kids": [node]}
    return [node]


def test_bookmarks_below_the_depth_limit_are_reported_as_cut(env):
    """深さの上限より下のしおりは返らない。落とした物があるときは、途中までの印と理由の印を付ける。"""
    book_pdf(env.wd / "deep.pdf", 2, outline=_nested(20) + [{"title": "後ろ", "page": 2}])
    r = _call(env, {"doc_id": "deep.pdf"})
    assert [b["level"] for b in r["bookmarks"]] == list(range(1, 16)) + [1] and r["count"] == 16
    assert r["truncated"] is True and r["depth_capped"] is True and "next_offset" not in r
    book_pdf(env.wd / "edge.pdf", 2, outline=_nested(15))
    edge = _call(env, {"doc_id": "edge.pdf"})
    assert edge["count"] == 15 and edge["truncated"] is False and "depth_capped" not in edge


def test_result_is_fitted_to_the_byte_budget_from_the_tail(env):
    book_pdf(env.wd / "a.pdf", 2, outline=[{"title": f"見出し {i:03d} " + "あ" * 40, "page": 1} for i in range(60)])
    full = _call(env, {"doc_id": "a.pdf"})
    assert len(full["bookmarks"]) == 60 and "byte_clipped" not in full
    r = _call(env, {"doc_id": "a.pdf"}, tool_result_max_bytes=3000)
    kept = len(r["bookmarks"])
    assert 0 < kept < 60 and r["truncated"] is True and r["byte_clipped"] is True and r["next_offset"] == kept
    assert r["count"] == 60 and r["bookmarks"] == full["bookmarks"][:kept]
    assert kb_base._result_byte_size(r) <= 3000
    one_more = {**r, "bookmarks": full["bookmarks"][:kept + 1], "next_offset": kept + 1}
    assert kb_base._result_byte_size(one_more) > 3000
    cont = _call(env, {"doc_id": "a.pdf", "offset": r["next_offset"]}, tool_result_max_bytes=3000)
    assert cont["bookmarks"][0] == full["bookmarks"][kept] and cont["next_offset"] > kept


def test_titles_are_redacted_before_they_are_cut(env):
    secret = "sk-" + "a1B2" * 8
    book_pdf(env.wd / "a.pdf", 2, outline=[
        {"title": f"token={secret}", "page": 1},
        {"title": f"api_key={secret} " + "長" * 400, "page": 2},
        {"title": "短い題", "page": 2}])
    r = _call(env, {"doc_id": "a.pdf"})
    assert secret not in json.dumps(r, ensure_ascii=False) and "a1B2" not in json.dumps(r, ensure_ascii=False)
    assert r["bookmarks"][0]["title"] == "token=[REDACTED]"
    assert r["bookmarks"][1]["title"] == "api_key=[REDACTED] " + "長" * 281 and r["bookmarks"][1]["title_truncated"] is True
    assert r["titles_truncated"] is True and "title_truncated" not in r["bookmarks"][2]


def test_time_is_checked_for_every_bookmark_that_is_returned(env, monkeypatch):
    """返す範囲のしおりは 1 件ごとに時間と期限を見る（1 件が重い PDF で、期限を大きく超えて読み続けない）。"""
    from sherpa import grep_tool
    from sherpa.original_read import base as read_base
    book_pdf(env.wd / "a.pdf", 2, outline=[{"title": f"t{i}", "page": 1} for i in range(40)])
    clock = {"now": 1000.0}

    def tick_clock() -> float:
        clock["now"] += 1.0
        return clock["now"]

    read = []
    real = pdf_outline._bookmark_item
    monkeypatch.setattr(pdf_outline, "_bookmark_item", lambda bm, *a: read.append(1) or real(bm, *a))
    monkeypatch.setattr(read_base.time, "monotonic", tick_clock)
    assert _call(env, {"doc_id": "a.pdf"}) == {"error": "大きすぎて開けません（時間）"}   # 読取の時間（既定 10 秒）
    assert 0 < len(read) <= 12
    read.clear()
    clock["now"] = 1000.0
    with pytest.raises(grep_tool.GrepDeadlineExceeded):
        _call(env, {"doc_id": "a.pdf"}, deadline=1010.0)
    assert 0 < len(read) <= 12


def test_a_huge_title_is_cut_before_it_is_redacted(env, monkeypatch):
    """大きい題は、伏せ字にかける前に決まった長さで切る。切れ目にかかった語は落とし、秘密の文字列の途中の残りを返さない。"""
    secret = "sk-" + "a1B2" * 8
    cut = pdf_outline._BOOKMARK_TITLE_READ_CHARS
    book_pdf(env.wd / "a.pdf", 1, outline=[
        {"title": "概要 " + "長" * 200_000, "page": 1},
        {"title": f"token={'x' * (cut - 16)} {secret} 後ろ", "page": 1},   # 秘密の文字列が切れ目をまたぐ
        {"title": "短い題", "page": 1}])
    seen = []
    monkeypatch.setattr(kb_base, "_redact", lambda text, _real=kb_base._redact: seen.append(len(text)) or _real(text))
    r = _call(env, {"doc_id": "a.pdf"})
    assert max(seen[:3]) <= cut
    first, second, third = r["bookmarks"]
    assert first["title"] == "概要 " + "長" * 297 and first["title_truncated"] is True
    assert second["title"] == "token=[REDACTED] " and second["title_truncated"] is True and "a1B2" not in json.dumps(r)
    assert third == {"level": 1, "title": "短い題", "page": 1} and r["titles_truncated"] is True


@pytest.mark.parametrize("title", [
    "第1章 概要 " + "本文 " * 3000,
    "password=pw-12345 の説明 " + "長い題 " * 2000,
    "あ" * 280 + " token=abc123 " + "い" * 6000,
    "前置き " + "sk-" + "a1B2" * 8 + " " + "word " * 2000,
    "x" * 240 + " api_key=" + "k" * 40 + " " + "後ろ " * 2000,
    "題 " * 2040 + "sk-" + "a1B2" * 8 + " 後ろ",
])
def test_cutting_a_long_title_first_gives_the_same_first_characters_as_redacting_all_of_it(env, title):
    book_pdf(env.wd / "a.pdf", 1, outline=[{"title": title, "page": 1}])
    assert len(title) > pdf_outline._BOOKMARK_TITLE_READ_CHARS
    got = _call(env, {"doc_id": "a.pdf"})["bookmarks"][0]
    assert got["title"] == kb_base._redact(title)[:300] and got["title_truncated"] is True


def test_circular_bookmarks_end_and_broken_pdf_is_an_explicit_error(env):
    book_pdf(env.wd / "loop.pdf", 3, outline=[{"title": "A", "page": 1}, {"title": "B", "page": 2}], loop=True)
    r = _call(env, {"doc_id": "loop.pdf"})
    assert _flat(r) == [(1, "A", 1), (1, "B", 2)] and r["count"] == 2
    (env.wd / "broken.pdf").write_bytes(b"%PDF-1.4\nnot a pdf")
    broken, docs, _c, _k = _run(env, {"doc_id": "broken.pdf"})
    assert broken == {"error": "PDF を開けませんでした", "error_code": "pdf_open_failed"} and docs == set()


def test_guards_are_those_of_the_original_readers_and_nothing_is_read_before_them(env, monkeypatch):
    book_pdf(env.wd / "4期" / "a.pdf", 2, outline=[{"title": "A", "page": 1}])
    book_pdf(env.wd / "5期" / "b.pdf", 2, outline=[{"title": "B", "page": 1}])
    book_pdf(env.wd / "credentials.pdf", 2, outline=[{"title": "C", "page": 1}])
    outside = env.tmp / "outside.pdf"
    book_pdf(outside, 2, outline=[{"title": "O", "page": 1}])
    (env.wd / "link.pdf").symlink_to(outside)
    (env.wd / "linkdir").symlink_to(env.tmp)
    (env.wd / "note.txt").write_text("x")
    opened = []
    real = pdf_outline.pdf_bookmarks
    monkeypatch.setattr(pdf_outline, "pdf_bookmarks", lambda f, **kw: opened.append(1) or real(f, **kw))
    for bad in ("../outside.pdf", "4期/../../outside.pdf", str(outside), "credentials.pdf", "link.pdf",
                "linkdir/outside.pdf", "note.txt", "", "4期\\a.pdf"):
        assert _call(env, {"doc_id": bad}) == DENIED, bad
    missing = _call(env, {"doc_id": "missing.pdf"})  # 無い資料の一覧は台帳の行からだけ作る（台帳の無いこの資料フォルダでは付かない）
    assert missing == DENIED
    assert _call(env, {"doc_id": "5期/b.pdf"}, scope=["4期"]) == DENIED
    assert _call(env, {"doc_id": "4期/a.pdf"}, layer="code") == {"error": "探す対象がソースに限定されています"}
    monkeypatch.setenv(path_rules.ENV_KEY, json.dumps({env.world: [{"path": "5期", "kind": "exclude"}]}))
    assert _call(env, {"doc_id": "5期/b.pdf"}) == path_rules.excluded_result()
    assert opened == []
    assert _call(env, {"doc_id": "4期/a.pdf"}, scope=["4期"])["count"] == 1 and opened == [1]


def test_past_deadline_is_refused_at_the_entry_and_size_limit_is_checked(env, monkeypatch):
    from sherpa import grep_tool
    book_pdf(env.wd / "a.pdf", 2, outline=[{"title": "A", "page": 1}])
    with pytest.raises(grep_tool.GrepDeadlineExceeded):
        _call(env, {"doc_id": "a.pdf"}, deadline=1.0)
    monkeypatch.setenv("SHERPA_DOC_READ_MAX_BYTES", "100")
    assert _call(env, {"doc_id": "a.pdf"}) == {"error": "大きすぎて開けません（サイズ）"}


def test_reads_in_parallel_threads_return_the_same_bookmarks(env):
    book_pdf(env.wd / "a.pdf", 6, outline=OUTLINE)
    out: list = []

    def work():
        for _ in range(5):
            out.append(_flat(_call(env, {"doc_id": "a.pdf"})))

    threads = [threading.Thread(target=work) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert out == [FLAT] * 30


def test_reader_closes_the_file_it_was_given(env):
    book_pdf(env.wd / "a.pdf", 2, outline=[{"title": "A", "page": 1}])
    for path in (env.wd / "a.pdf", Path(__file__)):
        f = open(path, "rb")
        pdf_outline.pdf_bookmarks(f)
        assert f.closed


@pytest.mark.parametrize("env_vars", [{}, {"SHERPA_MCP_LAYER": "docs"}, {"SHERPA_MCP_TOOLSET": "plan"},
                                      {"SHERPA_MCP_TOOLSET": "plain"}, {"SHERPA_MCP_IMAGE_INPUT": "0"}])
def test_tool_is_listed_with_the_pdf_readers_and_has_its_description_and_schema(monkeypatch, env_vars, all_reader_kinds):
    monkeypatch.setenv("SHERPA_MCP_WORLD", "v1")
    for name in ("SHERPA_MCP_SCOPE", "SHERPA_MCP_LAYER", "SHERPA_MCP_TOOLSET", "SHERPA_MCP_IMAGE_INPUT"):
        monkeypatch.delenv(name, raising=False)
    for key, value in env_vars.items():
        monkeypatch.setenv(key, value)
    assert ("pdf_bookmarks" in {d["name"] for d in mcp_server._tool_defs()}) is (env_vars not in ({"SHERPA_MCP_TOOLSET": "plain"},))
    assert agentic_search._PARAMS_PDF_BOOKMARKS["required"] == ["doc_id"]
    assert set(agentic_search._PARAMS_PDF_BOOKMARKS["properties"]) == {"doc_id", "offset"}
    assert "next_offset" in agentic_search._DESC_PDF_BOOKMARKS and "has_bookmarks" in agentic_search._DESC_PDF_BOOKMARKS
