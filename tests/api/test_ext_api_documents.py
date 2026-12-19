"""外部連携 API の利用可能な機能と原本の取得。"""
from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path
from urllib.parse import quote
import pytest
from sherpa import agentic_search, ext, scope_sel, store, worlds
from sherpa.ext import doc_magic
from test_ext_api import (  # noqa: F401
    _TAX_DOC,
    _audit_writer_running,
    _capabilities,
    _db,
    _doc,
    _h,
    _key,
    _zip_bytes,
    client,
)

# ===== GET /ext/v1/capabilities =====

def test_capabilities_lists_worlds_and_capabilities():
    """`v1`（fixtures 直下・DB 未登録）は載るが、成功同期を通っていないため document_count/last_updated は null。"""
    r = _capabilities(_key("caps")["key"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"worlds"}
    w = next(w for w in body["worlds"] if w["world"] == "v1")
    assert set(w) == {"world", "document_count", "last_updated", "capabilities"}
    assert set(w["capabilities"]) == {"search", "doc", "codex_jobs", "embed", "convert",
                                      "methods", "folders", "changes", "doc_status"}
    for cap in w["capabilities"].values():
        assert isinstance(cap["configured"], bool) and isinstance(cap["available"], bool)
        # reason は configured/available のどちらかが偽のときだけ付く
        assert ("reason" in cap) == (not (cap["configured"] and cap["available"]))


def test_capabilities_distinguishes_configured_from_runnable(monkeypatch):
    """Codex は構成済みでも CLI が無ければ「設定済み・今は実行不可」（閉じた語彙の理由付き）。"""
    from sherpa import codex_jobs_worker
    monkeypatch.setattr(codex_jobs_worker, "capability", lambda: (True, False, "codex_cli_missing"))
    r = _capabilities(_key("capsrun")["key"])
    assert r.status_code == 200, r.text
    w = next(w for w in r.json()["worlds"] if w["world"] == "v1")
    assert w["capabilities"]["codex_jobs"] == {
        "configured": True, "available": False, "reason": "codex_cli_missing"}
    assert w["capabilities"]["convert"] == {"configured": True, "available": True}


@pytest.mark.parametrize("wid, sig, count, confirmed", [
    ("confirmed-world", "abc123", 42, True),
    ("pending-world", "", 7, False),   # 取り込み開始時の pre-invalidate（last_sig=""）＝未確定
], ids=["confirmed", "unconfirmed"])
def test_capabilities_document_count_only_when_sync_confirmed(monkeypatch, tmp_path, wid, sig, count,
                                                              confirmed):
    root = Path("fixtures/corpus/v1").resolve() if confirmed else tmp_path
    store.upsert_world(wid, str(root))
    try:
        store.set_world_sig(wid, sig, doc_count=count)
        r = _capabilities(_key("capsconfirm")["key"])
    finally:
        with store._connect() as conn:
            conn.execute("DELETE FROM public.search_publications WHERE world=%s", (wid,))
        store.delete_world_row(wid)
    assert r.status_code == 200, r.text
    world = next(w for w in r.json()["worlds"] if w["world"] == wid)
    if confirmed:
        assert world["document_count"] == count
        assert world["last_updated"] is not None
    else:
        assert world["document_count"] is None
        assert world["last_updated"] is None


def test_capabilities_does_not_fabricate_v1_when_nothing_exists(monkeypatch):
    """world が 1 件も無いとき、UI 向けの ["v1"] フォールバック（`list_worlds`）は使わず空を返す。"""
    monkeypatch.setattr(store, "list_worlds_db", lambda: [])
    monkeypatch.setattr(worlds, "discover_fs_world_ids_strict", lambda: [])

    def _must_not_be_called():
        raise AssertionError("list_worlds()（UI 向け [\"v1\"] フォールバック付き）を使ってはいけない")

    monkeypatch.setattr(worlds, "list_worlds", _must_not_be_called)
    monkeypatch.setattr(worlds, "discover_world_ids", _must_not_be_called)

    r = _capabilities(_key("nofakev1")["key"])
    assert r.status_code == 200, r.text
    assert r.json()["worlds"] == []


# ===== GET /ext/v1/doc =====

def test_doc_download_roundtrip():
    r = _doc("v1", _TAX_DOC, _key("doc")["key"])
    assert r.status_code == 200, r.text
    original = Path("fixtures/corpus/v1", _TAX_DOC).read_bytes()
    assert r.content
    assert r.content == original
    assert r.headers["x-document-version"] == hashlib.sha256(original).hexdigest()
    assert r.headers["content-type"] == "text/markdown; charset=utf-8"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "private, no-store"
    # 非 ASCII ファイル名は RFC 5987 形式で返る。
    assert r.headers["content-disposition"] == f"attachment; filename*=utf-8''{quote('消費税法.md')}"
    assert r.headers["content-length"] == str(len(original))


@pytest.mark.parametrize("world, path", [
    ("v1", "no/such/file.md"),
    ("v1", "semantic/l_extract.json"),          # doctype 対応種別外
    ("v1", "../../../../etc/passwd.md"),        # traversal
    ("no-such-world-xyz", "a.md"),
], ids=["unknown_path", "unsupported_doctype", "traversal", "unknown_world"])
def test_doc_not_found_404(world, path):
    assert _doc(world, path, _key("docnf")["key"]).status_code == 404


def test_doc_size_limit(monkeypatch):
    monkeypatch.setattr(ext.doc, "_DOC_MAX_BYTES", 10)
    assert _doc("v1", _TAX_DOC, _key("docsize")["key"]).status_code == 413


# ===== GET /ext/v1/doc: symlink 差し替え耐性・マジック検証（低レベル安全性） =====
#
# `worlds.resolve_external_world` を任意の一時ディレクトリへ差し替え、`safe_open` の実 O_NOFOLLOW walk を
# 実ファイルシステム上で検証する。

def _mock_external_world(monkeypatch, root, *, world_dir=False):
    """外部 API 専用の strict resolver を一時ディレクトリへ向ける。`world_dir=True` は内容判定
    （`status_document_doctype`→`worlds.world_dir`）も同じ root へ向ける（未登録拡張子の内容判定用）。"""
    monkeypatch.setattr(worlds, "resolve_external_world",
                        lambda w, **kw: worlds.ExternalWorldResolution("ok", root))
    if world_dir:
        monkeypatch.setattr(worlds, "world_dir", lambda w: root)


def _file(name, data):
    def setup(root, outside):
        (root / name).write_bytes(data)
        return data
    return setup


def _zip_file(name, members):
    def setup(root, outside):
        (root / name).write_bytes(_zip_bytes(members))
    return setup


def _symlinked_dir(root, outside):
    (outside / "secret.md").write_text("外部の内容", encoding="utf-8")
    (root / "evil_link").symlink_to(outside, target_is_directory=True)


def _symlinked_file(root, outside):
    target = outside / "secret.md"
    target.write_text("外部の内容", encoding="utf-8")
    (root / "link.md").symlink_to(target)


def _cfb_header_bytes(*, major: int = 3, sector_shift: int = 9) -> bytes:
    import struct
    header = bytearray(512)
    header[0:8] = doc_magic._OLE2_MAGIC
    struct.pack_into("<HH", header, 24, 0, major)
    struct.pack_into("<H", header, 28, 0xFFFE)
    struct.pack_into("<H", header, 30, sector_shift)
    return bytes(header)


_PDF = b"%PDF-1.4\n%dummy pdf content\n"
_UTF8_TEXT = "こんにちは"

# (setup, 要求パス, 期待ステータス, 期待 content-type（None は見ない）, world_dir も差し替え, ext_api 定数の上書き)
_DOC_CASES = {
    # symlink: 中間ディレクトリでも対象ファイル自体でも、world 外へ出る経路は 404
    "symlink_in_path": (_symlinked_dir, "evil_link/secret.md", 404, None, False, {}),
    "symlink_file_itself": (_symlinked_file, "link.md", 404, None, False, {}),
    # マジック検証（拡張子偽装は 415・一致は配信）
    "magic_mismatch_pdf": (_file("fake.pdf", b"this is not a pdf file at all"), "fake.pdf", 415, None,
                           False, {}),
    "real_pdf": (_file("real.pdf", _PDF), "real.pdf", 200, "application/pdf", False, {}),
    "cross_format_image": (_file("fake.jpg", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32), "fake.jpg", 415,
                           None, False, {}),
    "bigtiff": (_file("big.tif", b"II+\x00" + b"\x08\x00\x00\x00" + b"\x00" * 32), "big.tif", 200,
                None, False, {}),
    "ooxml_empty_zip": (_zip_file("empty.docx", []), "empty.docx", 415, None, False, {}),
    "ooxml_cross_format": (_zip_file("mislabeled.docx", [("[Content_Types].xml", "<Types/>"),
                                                         ("xl/workbook.xml", "<workbook/>")]),
                           "mislabeled.docx", 415, None, False, {}),
    "ooxml_valid": (_zip_file("real.docx", [("[Content_Types].xml", "<Types/>"),
                                            ("word/document.xml", "<document/>")]),
                    "real.docx", 200, None, False, {}),
    "ooxml_too_many_members": (_zip_file("many.docx", [("[Content_Types].xml", "<Types/>"),
                                                       ("word/document.xml", "<document/>")]
                                         + [(f"extra/{i}.txt", "x") for i in range(10)]),
                               "many.docx", 415, None, False, {"_ZIP_MAX_MEMBERS": 3}),
    # legacy Office: OLE2 でない旧形式は拒否せず、壊れた CFB ヘッダは 415
    "pre_ole2_xls": (_file("legacy.xls", b"\x09\x00\x04\x00not really biff but not ole2 either"),
                     "legacy.xls", 200, None, False, {}),
    "valid_cfb_doc": (_file("real.doc", _cfb_header_bytes() + b"\x00" * 512), "real.doc", 200,
                      "application/octet-stream", False, {}),
    "malformed_cfb_xls": (_file("fake.xls", _cfb_header_bytes(major=3, sector_shift=12) + b"\x00" * 512),
                          "fake.xls", 415, None, False, {}),
    # テキストの charset: UTF-8 でなければ宣言を外し、検証上限超過も「未検証」として宣言しない
    "charset_invalid_utf8": (_file("sjis.txt", _UTF8_TEXT.encode("shift_jis")), "sjis.txt", 200,
                             "text/plain", False, {}),
    "charset_valid_utf8": (_file("utf8.txt", _UTF8_TEXT.encode("utf-8")), "utf8.txt", 200,
                           "text/plain; charset=utf-8", False, {}),
    "charset_over_validation_cap": (_file("big.txt", ("あ" * 200).encode("utf-8")), "big.txt", 200,
                                    "text/plain", False, {"_UTF8_VALIDATE_CAP": 100}),
    # 対象外: 重要度設定ファイル・内容判定で対象外のバイナリ・秘匿名は 404、読めるテキストは未登録拡張子でも配信
    "importance_control_file": (_file("_重要度.txt", "*.md: 高\n".encode("utf-8")), "_重要度.txt", 404,
                                None, False, {}),
    "unregistered_ext_text": (_file("app.zzz", b"readable plain text content\n"), "app.zzz", 200,
                              None, True, {}),
    "unregistered_ext_binary": (_file("blob.bin", b"\x00\x01\x02binary\xff\xfe" * 10), "blob.bin", 404,
                                None, True, {}),
    "sensitive_name": (_file(".env", b"API_KEY=secret\n"), ".env", 404, None, True, {}),
}


@pytest.mark.parametrize("case", list(_DOC_CASES))
def test_doc_serving_safety(tmp_path, monkeypatch, case):
    setup, rel, status, ctype, world_dir, patch = _DOC_CASES[case]
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    for k, v in patch.items():
        monkeypatch.setattr(next(m for m in (ext.convert, ext.doc, ext.zipsafe) if hasattr(m, k)), k, v)  # 定数を読むモジュール
    content = setup(root, outside)
    _mock_external_world(monkeypatch, root, world_dir=world_dir)

    r = _doc("docsafety", rel, _key("docfd")["key"])
    assert r.status_code == status, r.text
    if status == 200:
        assert r.headers["x-document-version"] == hashlib.sha256(r.content).hexdigest()
        assert ext.doc.document_version("docsafety", rel) == r.headers["x-document-version"]
    else:
        assert "x-document-version" not in r.headers
        assert ext.doc.document_version("docsafety", rel) is None
    if status == 200 and content is not None:
        assert r.content == content
    if ctype is not None:
        assert r.headers["content-type"] == ctype


def test_doc_range_uses_whole_document_version(tmp_path, monkeypatch):
    _mock_external_world(monkeypatch, tmp_path, world_dir=True)
    original = b"sample content"
    (tmp_path / "sample.md").write_bytes(original)
    r = client.get("/ext/v1/doc", params={"world": "docsafety", "path": "sample.md"},
                   headers={**_h(_key("docrange")["key"]), "Range": "bytes=1-4"})
    assert r.status_code == 206
    assert r.content == original[1:5]
    assert r.headers["x-document-version"] == hashlib.sha256(original).hexdigest()


def test_doc_snapshot_survives_write_after_headers(tmp_path, monkeypatch):
    from types import SimpleNamespace

    _mock_external_world(monkeypatch, tmp_path, world_dir=True)
    file = tmp_path / "sample.md"
    file.write_bytes(b"before")
    response = ext.doc._download("docsafety", file.name, SimpleNamespace(detail={}))
    try:
        file.write_bytes(b"after!")
        assert response.headers["x-document-version"] == hashlib.sha256(b"before").hexdigest()
        assert b"".join(response._iter(0, 6)) == b"before"
        assert ext.doc.document_version("docsafety", file.name) == hashlib.sha256(b"after!").hexdigest()
    finally:
        response._owner.close()


def test_doc_published_version_requires_matching_file(tmp_path, monkeypatch):
    _mock_external_world(monkeypatch, tmp_path, world_dir=True)
    file = tmp_path / "sample.md"
    file.write_bytes(b"before")
    st = file.stat()
    version = hashlib.sha256(file.read_bytes()).hexdigest()
    published = [st.st_mtime_ns, st.st_ctime_ns, st.st_size, version]
    assert ext.doc.document_version("docsafety", file.name, root=tmp_path, published=published) == version
    file.write_bytes(b"after!")
    os.utime(file, ns=(st.st_atime_ns, st.st_mtime_ns + 1000000000))
    assert ext.doc.document_version("docsafety", file.name, root=tmp_path, published=published) is None
    assert ext.doc.document_version("docsafety", file.name, root=tmp_path) != version


def test_doc_version_io_error_does_not_mean_deleted(tmp_path, monkeypatch):
    from fastapi import HTTPException

    _mock_external_world(monkeypatch, tmp_path, world_dir=True)
    (tmp_path / "sample.md").write_bytes(b"sample")

    def unavailable(*args):
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(ext.doc.safe_open, "open_file_nofollow_walk", unavailable)
    with pytest.raises(HTTPException) as exc:
        ext.doc.document_version("docsafety", "sample.md")
    assert exc.value.status_code == 503


def test_doc_rejects_dot_segment_path_tricks_matching_content_check(tmp_path, monkeypatch):
    """`./`・`.//`・`a/./b`・末尾 `/.`（`%2e` 含む）は、配信側（`_doc_path_segments`）と内容判定側
    （`status_document_doctype`→`resolve_path`）のどちらも同じ正規化（`valid_rel_parts`）で拒否する
    ——食い違うと内容判定は「読み取り不可」で通り、配信側だけが実ファイルを返す（秘密鍵の漏洩経路）。
    実ファイルで再現する（モックでは穴が再現できない）。秘密鍵の中身は出さずステータスだけ見る。"""
    root = tmp_path / "root"
    root.mkdir()
    (root / "blob.zzz").write_text(
        "-----BEGIN RSA PRIVATE KEY-----\n" + "A" * 64 + "\n-----END RSA PRIVATE KEY-----\n",
        encoding="utf-8")
    (root / "sub").mkdir()
    (root / "sub" / "note.zzz").write_text("readable plain text\n", encoding="utf-8")   # トリック無しなら読める
    _mock_external_world(monkeypatch, root, world_dir=True)
    key = _key("docdot")["key"]

    for tricky in ("./blob.zzz", ".//blob.zzz", "sub/./note.zzz", "note.zzz/.", "sub/note.zzz/."):
        r = client.get("/ext/v1/doc", params={"world": "docsafety", "path": tricky}, headers=_h(key))
        assert r.status_code == 404, tricky
    # URL エンコード表現が HTTP 層でデコードされた後も拒否される。
    for qs in ("path=%2eblob.zzz", "path=sub%2f%2enote.zzz"):
        r = client.get(f"/ext/v1/doc?world=docsafety&{qs}", headers=_h(key))
        assert r.status_code == 404, r.text

    r = _doc("docsafety", "sub/note.zzz", key)   # トリック無しは取得できる（回帰）
    assert r.status_code == 200, r.text
    assert r.content == b"readable plain text\n"


def _build_deep_tree_with_leaves(root, num_segments: int, seg_len: int, leaves: dict) -> dict:
    """PATH_MAX を超える深いディレクトリ木を dir_fd 相対の syscall だけで構築し（累積パス文字列は
    作らない＝配信側 `safe_open.open_file_nofollow_walk` と同じ経路）、`leaves`（{名前: バイト列}）を
    最深ディレクトリへ書く。戻り値は {名前: world root からの相対 rel}。"""
    segs = ["あ" * seg_len] * num_segments
    dir_fd = os.open(str(root), os.O_DIRECTORY)
    try:
        for seg in segs:
            try:
                os.mkdir(seg, dir_fd=dir_fd)
            except FileExistsError:
                pass
            new_fd = os.open(seg, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = new_fd
        for name, content in leaves.items():
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600, dir_fd=dir_fd)
            try:
                os.write(fd, content)
            finally:
                os.close(fd)
    finally:
        os.close(dir_fd)
    prefix = "/".join(segs)
    return {name: f"{prefix}/{name}" for name in leaves}


def test_doc_rejects_path_too_long_for_content_check_even_though_serving_would_succeed(
        tmp_path, monkeypatch):
    """内容判定は累積パスを `os.lstat` するためパスが長すぎると判定不能（ENAMETOOLONG）になるが、
    配信側は dir_fd 相対で同じファイルを開ける。判定不能を「対象外ではない」に丸めると判定できなかった
    ファイルが配信される（fail-open）。PEM 秘密鍵ヘッダ入りと読めるテキストの両方（同じ長さ）で、
    判定できない以上は内容に関わらず拒否することを固定する（`verify_doc_exists` にも同じ fail-closed）。"""
    root = tmp_path / "root"
    root.mkdir()
    leaves = _build_deep_tree_with_leaves(root, 18, 80, {
        "secret.zzz": b"-----BEGIN RSA PRIVATE KEY-----\n" + b"A" * 64
                      + b"\n-----END RSA PRIVATE KEY-----\n",
        "plain.zzz": b"readable plain text\n",
    })
    with pytest.raises(OSError) as ei:
        root.joinpath(*(["あ" * 80] * 18), "secret.zzz").stat()
    assert ei.value.errno == errno.ENAMETOOLONG, f"想定外の errno（この環境の PATH_MAX 設定を確認）: {ei.value}"

    _mock_external_world(monkeypatch, root, world_dir=True)
    key = _key("docdeep")["key"]
    for rel in leaves.values():
        r = client.get("/ext/v1/doc", params={"world": "docsafety", "path": rel}, headers=_h(key))
        assert r.status_code == 404, rel

    (root / "normal.zzz").write_bytes(b"ok\n")   # 通常の長さの正常ファイルは取得できる（回帰）
    r = client.get("/ext/v1/doc", params={"world": "docsafety", "path": "normal.zzz"}, headers=_h(key))
    assert r.status_code == 200, r.text
    assert r.content == b"ok\n"

    for rel in leaves.values():
        assert agentic_search.verify_doc_exists(rel, "docsafety", scope_sel.ALL) is False, rel
    assert agentic_search.verify_doc_exists("normal.zzz", "docsafety", scope_sel.ALL) is True
