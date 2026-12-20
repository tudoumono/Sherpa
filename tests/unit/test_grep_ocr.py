"""grep が OCR の平文を歩く: 範囲・秘匿・除外は原本の名前で効く・本文を押し出さない別の枠・未処理の数・追加の平文が次の検索で当たる。"""
from __future__ import annotations

import hashlib
import json
import os
import uuid

import pytest
from PIL import Image

from sherpa import grep_ocr, image_input, rg_search, scope_sel, store, worlds
from sherpa import grep_tool as G
from sherpa import tool_dispatch as TD
from sherpa.ingest import ocr_text

pytestmark = pytest.mark.skipif(rg_search.find_rg() is None, reason="rg が無い")

_SHA = "sha256:" + "a" * 64
_IMG = "sha256:" + "b" * 64


def _page(rel: str, body: str, *, page: int | None = None, kind: str | None = None, location: dict | None = None) -> str:
    """平文を `ocr_text.render` で作る（DB の仕事の行の形）。"""
    if location is None:
        location = {"page": page, "scanned": True} if page else {"sheet": "手順", "cell_range": "C3:E9"}
    route = {"route_input_id": "r1", "input_kind": "asset", "asset_sha256": _IMG, "asset_rel_path": "img1.png",
             "document_kind": kind, "location": location}
    payload = {"inputs": [{"asset_sha256": _IMG}], "observations": [{"text": line, "searchable": True} for line in body.splitlines()]}
    return ocr_text.render(rel, source_content_hash=_SHA, published_hash=_SHA, engine_profile_hash=_SHA,
                           rows=[{"route_input": route, "result_payload": payload}])


@pytest.fixture
def world(monkeypatch, tmp_path):
    """原本の木・派生・観測の置き場を tmp_path に置いた資料フォルダ（DB の登録は使わない）。"""
    name = "ocrgrep" + uuid.uuid4().hex[:8]
    kb = tmp_path / "kb"
    (kb / name).mkdir(parents=True)
    monkeypatch.setenv("SHERPA_KB_DIR", str(kb))
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setenv("SHERPA_OBSERVATION_DIR", str(tmp_path / "obs"))
    monkeypatch.setenv("SHERPA_MCP_PATH_RULES", "")
    monkeypatch.delenv("SHERPA_USE_FIXTURES", raising=False)
    for env in ("SHERPA_MCP_WORLD", "SHERPA_MCP_WORLD_ROOT"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(store, "get_world", lambda world_id: None)
    monkeypatch.setattr(store, "get_world_root", lambda world_id: None)
    return name


def _put(world: str, files: dict) -> None:
    for rel, body in files.items():
        path = worlds.world_dir(world) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")


def _ocr(world: str, rel: str, body: str, **kw) -> None:
    ocr_text.write(ocr_text.tree_dir(worlds.observation_dir(world)), rel, _page(rel, body, **kw))


def test_ocr_hits_are_marked_and_obey_scope_sensitive_and_exclusion(world, monkeypatch):
    _ocr(world, "sysA/画面.xlsx", "顧客情報変更\n保存")
    _ocr(world, "sysB/他.xlsx", "顧客情報変更")
    _ocr(world, "sysA/credentials.xlsx", "顧客情報変更")
    _ocr(world, "sysA/外す/除外.xlsx", "顧客情報変更")
    monkeypatch.setenv("SHERPA_MCP_PATH_RULES", json.dumps({world: [{"path": "sysA/外す", "kind": "exclude"}]}))

    hits = G.grep_search("顧客情報変更", world, scope_paths=["sysA"], ocr=True)
    assert [h["doc_id"] for h in hits] == ["sysA/画面.xlsx"]
    assert hits[0]["source"] == "ocr" and hits[0]["ocr"]["places"] == ["シート「手順」 C3:E9"]
    assert hits[0]["ocr"]["image_id"] == "img1.png" and hits[0]["ocr"]["read_doc_id"] == "sysA/画面.xlsx.ocr.md"
    assert G.grep_search("顧客情報変更", world, scope_paths=["sysA"]) == []          # OCR を頼まない呼び出しは歩かない
    assert G.grep_search("顧客情報変更", world, scope_paths=["sysA"], layer="code", ocr=True) == []
    assert G.grep_search("手順", world, ocr=True, scope_paths=scope_sel.ALL) == []                                 # 見出し（場所・原本の名前）は当たりにしない


def test_ocr_hits_have_their_own_quota_and_never_push_out_body_hits(world, monkeypatch):
    monkeypatch.setattr(grep_ocr, "OCR_MORE_COUNT_MAX", 3)
    _put(world, {f"src/p{i}.txt": "KEYWORD 本文\n" for i in range(6)})
    for i in range(8):
        _ocr(world, f"docs/s{i}.pdf", "KEYWORD 画像", page=1, kind="scan_pdf")
    stats: dict = {}
    hits = G.grep_search("KEYWORD", world, max_hits=6, stats=stats, ocr=True, scope_paths=scope_sel.ALL)
    assert [h.get("source") for h in hits] == [None] * 6 + ["ocr"] * 2
    assert stats["ocr_more_hits"] == 3                                                    # 数える上限まで
    assert hits[-1]["ocr"]["document_kind"] == "スキャン PDF"
    assert hits[-1]["ocr"]["open"] == {"tool": "pdf_page_image", "doc_id": hits[-1]["doc_id"], "page": 1}
    assert all(h.get("source") != "ocr" for h in G.grep_search("KEYWORD", world, max_hits=6, offset=6, ocr=True, scope_paths=scope_sel.ALL))
    few = G.grep_search("KEYWORD", world, scope_paths=["src/p0.txt", "src/p1.txt", "src/p2.txt", "docs"], max_hits=6, ocr=True)
    assert [h.get("source") for h in few] == [None] * 3 + ["ocr"] * 2                    # 本文の空きを OCR で埋めない
    res, *_ = TD.run_tool("ripgrep_search", {"query": "KEYWORD"}, world,
                          ["src/p0.txt", "src/p1.txt", "src/p2.txt", "docs"], max_hits=4)
    assert len(res["hits"]) == 4 and "truncated" not in res and res["ocr_more_hits"] == 3  # OCR の当たりで上限に達したとは言わない


def _ocr_with_asset(world, rel):
    asset = worlds.derived_rag_dir(world) / (rel + ".assets") / "img1.png"
    asset.parent.mkdir(parents=True)
    Image.new("RGB", (40, 40)).save(asset)
    digest = "sha256:" + hashlib.sha256(asset.read_bytes()).hexdigest()
    body = _page(rel, "保留条件", location={}).replace(_IMG, digest)
    tree = ocr_text.tree_dir(worlds.observation_dir(world))
    ocr_text.write(tree, rel, body)
    return tree, body, asset


def test_ocr_image_hints_require_permission_and_matching_source_and_asset(world, monkeypatch):
    rel = "d/手順.png"
    tree, body, asset = _ocr_with_asset(world, rel)
    _ocr(world, "d/手順.pdf", "保留条件", page=2)
    _ocr(world, "d/手順.pptx", "保留条件", location={"slide": 3})
    _ocr(world, "d/手順.xlsx", "保留条件")

    def search():
        return {h["doc_id"]: h["ocr"] for h in G.grep_search("保留条件", world, scope_paths=["d"], ocr=True)}

    info = search()
    assert info[rel]["open"] == {"tool": "view_image", "path": str(asset)}
    assert info["d/手順.pdf"]["open"]["page"] == 2
    assert info["d/手順.pptx"]["open"] == {"tool": "pptx_slides", "doc_id": "d/手順.pptx", "pages": "3", "diagram": True}
    assert info["d/手順.xlsx"]["open"] == {"tool": "xlsx_range", "doc_id": "d/手順.xlsx", "sheet": "手順",
                                         "range": "C3:E9", "diagram": True}
    with monkeypatch.context() as patch:
        patch.setenv(image_input.MCP_ENV, "0")
        blocked = search()
        assert blocked.keys() == info.keys()
        for hit in blocked.values():
            assert "open" not in hit and hit["read_doc_id"].endswith(".ocr.md")
            assert "矢印" in hit["notice"] and "未確認" in hit["notice"]
    ocr_text.write(tree, rel, body.replace(rel, "d/別.png"))
    assert "open" not in search()[rel]
    ocr_text.write(tree, rel, body)
    Image.new("RGB", (41, 41)).save(asset)
    assert "open" not in search()[rel]


@pytest.mark.parametrize("rel", ["d/図.pptx", "d/図.xlsx", "d/図.pdf"])
def test_ocr_does_not_suggest_a_detached_asset_when_the_location_is_missing(world, rel):
    _ocr_with_asset(world, rel)
    hit, = G.grep_search("保留条件", world, scope_paths=["d"], ocr=True)
    assert "open" not in hit["ocr"]


def test_asset_hint_does_not_follow_links_or_trust_an_image_suffix(world):
    rel = "申請.xlsx"
    root = worlds.derived_rag_dir(world) / (rel + ".assets")
    subdir = root / "_metafile" / ("f" * 64)
    subdir.mkdir(parents=True)
    image = subdir / "render.png"
    Image.new("RGB", (40, 40)).save(image)
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    assert image_input.asset_hint(world, rel, image.relative_to(root).as_posix(), digest)["path"] == str(image)
    (root / "link").symlink_to(subdir, target_is_directory=True)
    (root / "link.png").symlink_to(image)
    for unsafe in ("link/render.png", "link.png", str(image), "../" + image.relative_to(root.parent).as_posix()):
        assert image_input.asset_hint(world, rel, unsafe, digest) is None
    image.write_bytes(b"not a picture")
    assert image_input.asset_hint(world, rel, image.relative_to(root).as_posix(), hashlib.sha256(image.read_bytes()).hexdigest()) is None


def test_newly_published_text_is_found_by_the_next_search(world):
    """候補の絞り込みの計画と検索のキャッシュの署名が、平文の追加・書き換え・削除で古くならない。"""
    _put(world, {"a.txt": "別の語\n"})
    _ocr(world, "d/x.xlsx", "古い文字")
    assert G.grep_search("新しい画面名", world, ocr=True, scope_paths=scope_sel.ALL) == []
    _ocr(world, "d/x.xlsx", "新しい画面名")
    _ocr(world, "d/y.xlsx", "新しい画面名 その2")
    assert [h["doc_id"] for h in G.grep_search("新しい画面名", world, ocr=True, scope_paths=scope_sel.ALL)] == ["d/x.xlsx", "d/y.xlsx"]
    ocr_text.remove(ocr_text.tree_dir(worlds.observation_dir(world)), "d/x.xlsx")
    assert [h["doc_id"] for h in G.grep_search("新しい画面名", world, ocr=True, scope_paths=scope_sel.ALL)] == ["d/y.xlsx"]
    assert [h["doc_id"] for h in G.grep_search("新しい画面名", world, scope_paths=["d/y.xlsx"], ocr=True)] == ["d/y.xlsx"]


def test_ripgrep_search_reports_pending_documents_and_read_around_opens_the_text(world):
    from sherpa.store import ocr_jobs
    from tests._replace_row import offline_row
    try:
        store.init_schema()
    except Exception as exc:
        pytest.skip(f"infra down: {exc}")
    _ocr(world, "d/x.xlsx", "画面名ABC\n保存ボタン")
    try:
        with ocr_jobs._connect() as connection:
            for rel, published in (("d/a.xlsx", None), ("d/b.xlsx", None), ("other/c.xlsx", None), ("d/x.xlsx", 1)):
                connection.execute(
                    "INSERT INTO ocr_documents (world, source_rel_path, change_seq, published_seq) VALUES (%s,%s,1,%s)",
                    (world, rel, published))
        res, docs, _cites, _ = TD.run_tool("ripgrep_search", {"query": "画面名ABC"}, world, ["d"])
        assert res["ocr_pending_docs"] == 2
        (hit,) = res["hits"]
        assert hit["source"] == "ocr" and hit["doc_id"] == "d/x.xlsx" and "truncated" not in res
        read, read_docs, _, _ = TD.run_tool("read_around", {"doc_id": hit["ocr"]["read_doc_id"], "line": hit["line"]},
                                            world, ["d"])
        assert "保存ボタン" in read["text"] and read_docs == {"d/x.xlsx"}
        outside, _, _, _ = TD.run_tool("read_around", {"doc_id": "d/x.xlsx.ocr.md", "line": 1}, world, ["other"])
        assert "error" in outside
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def test_missing_rg_is_an_explicit_error_not_a_silent_full_walk(world, monkeypatch):
    _put(world, {"a.txt": "KEYWORD\n"})
    monkeypatch.setattr(rg_search, "find_rg", lambda: None)
    with pytest.raises(rg_search.RgUnavailable):
        G.grep_search("KEYWORD", world, scope_paths=scope_sel.ALL)
    assert [h["doc_id"] for h in G.grep_search("KEYWORD", world, engine="python", scope_paths=scope_sel.ALL)] == ["a.txt"]
    assert not os.environ.get("SHERPA_USE_FIXTURES")


def test_deadline_in_the_ocr_part_keeps_the_body_hits_and_marks_only_the_ocr_part(world, monkeypatch):
    """OCR の平文を開いている間に期限を超えても、本文の当たりと期限までの OCR の当たりを返し、本文の打ち切りとは言わない。"""
    _put(world, {"a.txt": "KEYWORD 本文\n"})
    for i in range(3):
        _ocr(world, f"d/s{i}.xlsx", "KEYWORD 画像")
    real = G._scan_entry
    opened: list = []

    def _scan_then_expire(p, rel, is_derived, ctx):
        if is_derived == grep_ocr.OCR_ROOT:
            opened.append(rel)
            if len(opened) == 2:
                raise G.GrepDeadlineExceeded("grep 走査がデッドラインを超えました")
        return real(p, rel, is_derived, ctx)

    monkeypatch.setattr(G, "_scan_entry", _scan_then_expire)
    stats: dict = {}
    hits = G.grep_search("KEYWORD", world, max_hits=9, stats=stats, ocr=True, scope_paths=scope_sel.ALL)
    assert [(h["doc_id"], h.get("source")) for h in hits] == [("a.txt", None), ("d/s0.xlsx", "ocr")]
    assert stats == {"ocr_partial": True}


def test_multiple_terms_read_the_same_asset_once_per_search(world, monkeypatch):
    _, _, asset = _ocr_with_asset(world, "d/手順.png")
    reads = []
    fdopen = os.fdopen

    def track(fd, *args, **kwargs):
        if os.path.samestat(os.fstat(fd), asset.stat()):
            reads.append(fd)
        return fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(os, "fdopen", track)
    hits = G._grep_terms(["保留", "条件"], world, None, 6, ["d"], None, None, None, 0, {}, "python", ocr=True)
    assert [group[0]["ocr"]["open"]["path"] for group in hits.values()] == [str(asset)] * 2
    assert len(reads) == 1
    digest = hits["保留"][0]["ocr"]["image_sha256"]
    digests = {}
    assert image_input.asset_hint(world, "d/手順.png", asset.name, digest, digests=digests)
    Image.new("RGB", (41, 41)).save(asset)
    assert image_input.asset_hint(world, "d/手順.png", asset.name, digest, digests=digests) is None
    assert "open" not in G.grep_search("保留", world, scope_paths=["d"], ocr=True)[0]["ocr"]


def test_deadline_during_asset_check_keeps_body_and_ocr_without_image_hint(world, monkeypatch):
    _put(world, {"a.txt": "保留条件 本文\n"})
    _, _, asset = _ocr_with_asset(world, "d/手順.png")
    fdopen = os.fdopen
    now = [1.0]

    def expire(fd, *args, **kwargs):
        if os.path.samestat(os.fstat(fd), asset.stat()):
            now[0] = 3.0
        return fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(os, "fdopen", expire)
    monkeypatch.setattr(G.time, "monotonic", lambda: now[0])
    stats = {}
    hits = G.grep_search("保留条件", world, scope_paths=scope_sel.ALL, ocr=True, engine="python", deadline=2.0, stats=stats)
    assert [hit["doc_id"] for hit in hits] == ["a.txt", "d/手順.png"]
    assert "open" not in hits[1]["ocr"]
    assert stats == {"ocr_partial": True}


def test_reused_pdf_figure_does_not_pick_an_arbitrary_page():
    section = {"places": ["2ページ", "6ページ"], "pages": [2, 6]}
    assert grep_ocr._open_hint("sample", "資料.pdf", section, None, {}) is None
