"""個人ファイルの検索（`personal.search_files`）が、読み終えた後に解析の結果・開いたファイルを残さず、伏せ字を保つこと。
PDF・テキストは試験の中で作る架空のもの。
設計: docs/06-認証と個人領域.md §3
"""
from __future__ import annotations

import errno
import gc
import json
import os
import time
from collections import OrderedDict
from pathlib import Path

import pdfplumber
import pytest
from pdfplumber.utils.text import TextMap

from sherpa.original_read import base
from sherpa.parts.read import personal
from tests import _scan_pdf

pytestmark = pytest.mark.unit

_KEY_BODY = ["MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7fictional1",
             "Zq9Xk2LmN4pR7sT1vW3yA5bC8dE0fG2hJ4kL6mN8pQ0rS2tU4vW6xY8zA0bfic2"]


def _lines_pdf(path: Path, pages: list[list[str]]) -> None:
    """ページごとの行（ASCII）を文字の層に持つ PDF を組む。"""
    objs: list[bytes] = [b"", b""]

    def add(body: bytes) -> int:
        objs.append(body)
        return len(objs)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    kids = []
    for lines in pages:
        ops = b"".join(b"BT /F1 9 Tf 20 %d Td (%s) Tj ET\n" % (780 - 14 * i, ln.encode("latin-1"))
                       for i, ln in enumerate(lines))
        content = add(_scan_pdf._stream(ops))
        kids.append(add(("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Contents %d 0 R "
                         "/Resources << /Font << /F1 %d 0 R >> >> >>" % (content, font)).encode()))
    objs[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objs[1] = ("<< /Type /Pages /Kids [%s] /Count %d >>" % (" ".join(f"{k} 0 R" for k in kids), len(kids))).encode()
    _scan_pdf._write(path, objs)


def _ctx(tmp_path: Path, names: list[str]) -> personal.PersonalContext:
    return personal.PersonalContext(Path(os.path.realpath(tmp_path)) / "files", frozenset(names))


def _files(tmp_path: Path) -> Path:
    d = Path(os.path.realpath(tmp_path)) / "files"
    d.mkdir(exist_ok=True)
    return d


def _search(ctx, terms, **kw) -> dict:
    return personal.search_files(ctx, terms, deadline=time.monotonic() + 60, max_bytes=262144, **kw)


def _live(*classes) -> int:
    gc.collect()
    return sum(1 for o in gc.get_objects() if isinstance(o, classes))


def _open_fds() -> set[tuple[int, int, int]]:
    # 他の試験で開いたものが閉じても、検索で残ったファイルを見逃さない。
    opened = set()
    for name in os.listdir("/dev/fd"):
        fd = int(name)
        try:
            st = os.fstat(fd)
        except OSError as exc:
            if exc.errno == errno.EBADF:
                continue
            raise
        opened.add((fd, st.st_dev, st.st_ino))
    return opened


@pytest.fixture()
def fresh_cache(monkeypatch):
    monkeypatch.setattr(base, "_cache", OrderedDict())


@pytest.mark.parametrize("term, hits_max", [("nomatchword", 30), ("filler", 1)])
def test_pdf_search_leaves_no_parsed_pages_or_open_file_behind(tmp_path, fresh_cache, term, hits_max):
    _lines_pdf(_files(tmp_path) / "long.pdf",
               [[f"page {n} line {i} of fictional filler text" for i in range(5)] for n in range(1, 41)])
    ctx = _ctx(tmp_path, ["long.pdf"])
    before, fds = _live(pdfplumber.pdf.PDF, pdfplumber.page.Page, TextMap), _open_fds()
    out = _search(ctx, [term], hits_max=hits_max)
    assert out["files_searched"] == 1 and len(out["hits"]) == (0 if term == "nomatchword" else 1)
    assert _live(pdfplumber.pdf.PDF, pdfplumber.page.Page, TextMap) == before
    assert not (_open_fds() - fds)


def test_pdf_search_does_not_close_the_pdf_another_read_is_using(tmp_path, fresh_cache):
    _lines_pdf(_files(tmp_path) / "doc.pdf", [[f"page {n} fictional fruit"] for n in range(1, 13)])
    ctx = _ctx(tmp_path, ["doc.pdf"])
    first = personal.run_tool("personal_read", {"id": "personal:doc.pdf", "pages": "1-2"}, ctx)[0]
    assert [p["no"] for p in first["pages"]] == [1, 2]
    assert len(_search(ctx, ["fruit"])["hits"]) == 12
    again = personal.run_tool("personal_read", {"id": "personal:doc.pdf", "pages": "11-12"}, ctx)[0]
    assert [p["text"] for p in again["pages"]] == ["page 11 fictional fruit", "page 12 fictional fruit"]


def test_pdf_search_masks_a_key_that_spans_pages_and_starts_before_the_page_with_the_hit(tmp_path, fresh_cache):
    pages = [[f"page {n} plain"] for n in range(1, 14)]
    pages[9] = ["page 10 plain", "-----BEGIN PRIVATE KEY-----", _KEY_BODY[0]]
    pages[10] = [_KEY_BODY[1] + "fruit", _KEY_BODY[1]]
    pages[11] = [_KEY_BODY[0], "-----END PRIVATE KEY-----", "page 12 fruit after the key"]
    _lines_pdf(_files(tmp_path) / "key.pdf", pages)
    out = _search(_ctx(tmp_path, ["key.pdf"]), ["fruit"])
    dumped = json.dumps(out)
    assert not any(part in dumped for part in (_KEY_BODY[0][:30], _KEY_BODY[1][:30]))
    assert [h["loc"] for h in out["hits"]] == [{"page": 12}]
    assert "page 12 fruit after the key" in out["hits"][0]["text"]


def test_pdf_search_reports_a_file_with_image_only_pages_as_not_fully_read(tmp_path, fresh_cache):
    files = _files(tmp_path)
    _scan_pdf.book_pdf(files / "scan.pdf", 3, image=(40, 30))
    _lines_pdf(files / "text.pdf", [["fictional text page"], []])
    out = _search(_ctx(tmp_path, ["scan.pdf", "text.pdf"]), ["nomatchword"])
    assert out["files_searched"] == 2 and out["hits"] == []
    assert out["partial_files"] == ["personal:scan.pdf"]


class _Clock:
    """呼ばれるたびに 1 秒進む時計。"""

    def __init__(self):
        self.now = 0.0

    def monotonic(self) -> float:
        self.now += 1.0
        return self.now


def test_text_search_stops_at_the_deadline_in_the_middle_of_a_file_and_says_so(tmp_path, monkeypatch):
    lines = [f"filler line {i}" for i in range(4000)]
    lines[100], lines[3500] = "early fruit", "late fruit"
    (_files(tmp_path) / "long.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(personal, "time", _Clock())
    out = personal.search_files(_ctx(tmp_path, ["long.txt"]), ["fruit"], deadline=4.0, max_bytes=262144)
    assert out.get("deadline_exceeded") is True and out.get("notice")
    assert [h["loc"] for h in out["hits"]] == [{"line": 101}]
    assert out["partial_files"] == ["personal:long.txt"]


def test_text_search_does_not_hold_every_line_of_a_large_file(tmp_path):
    import tracemalloc
    path = _files(tmp_path) / "big.txt"
    with path.open("w", encoding="utf-8") as f:
        for i in range(40_000):
            f.write(f"fictional filler line number {i}\n")
    ctx = _ctx(tmp_path, ["big.txt"])
    tracemalloc.start()
    try:
        out = _search(ctx, ["nomatchword"])
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert out["files_searched"] == 1 and out["hits"] == []
    assert peak < path.stat().st_size // 4, peak


_REDACT_CASES = {
    "block": ["head fruit", "-----BEGIN PRIVATE KEY-----", _KEY_BODY[0], _KEY_BODY[1], "-----END PRIVATE KEY-----",
              "after fruit"],
    "unterminated": ["before fruit", "x -----BEGIN RSA PRIVATE KEY----- y", _KEY_BODY[0], "tail fruit"],
    "orphan_pair": ["start fruit", _KEY_BODY[0], "  " + _KEY_BODY[1][:30], "end fruit"],
    "short_pair": ["start fruit", "Ab3Cd4Ef5Gh6Ij7Kl8", "Mn9Op0Qr1St2Uv3Wx4", "end fruit"],
    "single_long": ["a fruit", "12: " + _KEY_BODY[1], "b fruit"],
    "single_medium": ["a fruit", "Ab3Cd4Ef5Gh6Ij7Kl8Mn9Op0Qr1St2Uv3Wx4Yz5Ab6", "b fruit"],
    "hex": ["a fruit", "0123456789abcdef0123456789abcdef0123456789abcdef", "0123456789ABCDEF0123456789ABCDEF01234567",
            "b fruit"],
    "orphan_at_end": ["a fruit", _KEY_BODY[0], _KEY_BODY[1]],
    "kv": ["password=fictional-secret-value fruit", "api_key: abcdefghijklmnopqrstuvwxyz012345 fruit"],
    "dense": [_KEY_BODY[i % 2] if i % 3 else f"line {i} fruit" for i in range(60)],
}


def _old_scan_text_hits(raw: list[str], lowered: list[str]) -> list[tuple[dict, str]]:
    from sherpa import redact_keys
    from sherpa.parts.read.kb_tools import base as kb_base
    red = redact_keys.KeyBlockRedactor(kb_base._redact_plain)
    lines = redact_keys.mask_orphan_key_body("\n".join(red(x) for x in raw)).split("\n")
    out = []
    for i, ln in enumerate(lines):
        if any(t in ln.lower() for t in lowered):
            text = "\n".join(f"{k + 1}: {lines[k]}" for k in range(max(0, i - 1), min(len(lines), i + 3)))
            out.append(({"line": i + 1}, text))
    return out


@pytest.mark.parametrize("case", sorted(_REDACT_CASES))
def test_text_search_masks_exactly_as_the_whole_file_redaction(tmp_path, case):
    raw = _REDACT_CASES[case]
    (_files(tmp_path) / "t.txt").write_text("\n".join(raw) + "\n", encoding="utf-8")
    terms = ["fruit", "redacted", "e"]
    out = _search(_ctx(tmp_path, ["t.txt"]), terms, hits_max=1000)
    assert [(h["loc"], h["text"]) for h in out["hits"]] == _old_scan_text_hits(raw, terms)
    dumped = json.dumps(out)
    assert _KEY_BODY[0][:30] not in dumped and "fictional-secret-value" not in dumped
