"""試験の土台の PDF を直接組む（値はすべて架空）。
- `three_page_pdf`: 3 ページ（1 ページ目＝画像だけ・2 ページ目＝空・3 ページ目＝文字だけ）。
- `book_pdf`: ページ数・しおり（行き先がアクションの形・行き先なし・循環も）・ページ全面の画像を指定して組む。
"""
from __future__ import annotations

import zlib
from pathlib import Path


def _stream(data: bytes, head: bytes = b"") -> bytes:
    return b"<< " + head + b"/Length %d >>\nstream\n" % len(data) + data + b"\nendstream"


def _write(path: Path, objs: list[bytes]) -> None:
    """オブジェクトの並び（1 番＝カタログ）を、相互参照表つきの PDF にして書く。"""
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % index + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))


def _outline_objs(outline: list[dict], pages: list[int], objs: list[bytes], loop: bool) -> int:
    """しおりの木をオブジェクトにして `objs` へ足し、根（/Outlines）の番号を返す。"""
    root = len(objs) + 1
    objs.append(b"")

    def build(items: list[dict], parent: int) -> list[int]:
        nums = []
        for _item in items:
            objs.append(b"")
            nums.append(len(objs))
        for i, (item, num) in enumerate(zip(items, nums)):
            body = "<< /Title <FEFF%s> /Parent %d 0 R " % (item["title"].encode("utf-16-be").hex().upper(), parent)
            if i:
                body += "/Prev %d 0 R " % nums[i - 1]
            if i + 1 < len(nums):
                body += "/Next %d 0 R " % nums[i + 1]
            elif loop and parent == root:
                body += "/Next %d 0 R " % nums[0]
            page = item.get("page")
            if page is not None:
                dest = "[%d 0 R /Fit]" % pages[page - 1]
                body += ("/A << /S /GoTo /D %s >> " % dest) if item.get("action") else ("/Dest %s " % dest)
            if item.get("extra"):
                body += item["extra"] + " "
            kids = build(item.get("kids") or [], num)
            if kids:
                body += "/First %d 0 R /Last %d 0 R /Count %d " % (kids[0], kids[-1], len(kids))
            objs[num - 1] = (body + ">>").encode()
        return nums

    top = build(outline, root)
    objs[root - 1] = ("<< /Type /Outlines /First %d 0 R /Last %d 0 R /Count %d >>" % (top[0], top[-1], len(top))).encode()
    return root


def book_pdf(path: Path, pages: int, *, outline: list[dict] | None = None, loop: bool = False,
             image: tuple[int, int] | None = None, fill: bool = False, size: tuple[int, int] = (300, 200)) -> None:
    """`pages` ページの PDF を直接組む。各ページは `PAGE n` の文字（`image=(幅, 高さ)` を渡すと、文字の代わりにページ全面の濃淡の画像。
    `fill` は文字の代わりに、ページ全面をページ番号 × 8 の濃さの灰色で塗る）。
    `outline` はしおりの木で、1 件は `{"title": 題, "page": 行き先の物理ページ（省略は行き先なし）, "action": 真なら行き先をアクション（GoTo）の形で書く, "extra": しおりの辞書へそのまま足す PDF の記述, "kids": [...]}`。
    `loop` は最上位の最後のしおりの次を最初のしおりにする（循環）。"""
    objs: list[bytes] = [b"", b""]

    def add(body: bytes) -> int:
        objs.append(body)
        return len(objs)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    w, h = size
    kids = []
    for no in range(1, pages + 1):
        if image:
            iw, ih = image
            row = bytes((x * 3 + no * 17) % 256 for x in range(iw))
            pixels = zlib.compress(b"".join(row[(y * 7) % iw:] + row[:(y * 7) % iw] for y in range(ih)), 1)
            xobj = add(_stream(pixels, b"/Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceGray "
                                       b"/BitsPerComponent 8 /Filter /FlateDecode " % (iw, ih)))
            content = add(_stream(b"q %d 0 0 %d 0 0 cm /Im1 Do Q" % (w, h)))
            resources = "/XObject << /Im1 %d 0 R >>" % xobj
        elif fill:
            content = add(_stream(b"%.4f g 0 0 %d %d re f" % (no * 8 % 256 / 255, w, h)))
            resources = ""
        else:
            content = add(_stream(b"BT /F1 24 Tf 20 %d Td (PAGE %d) Tj ET" % (h - 40, no)))
            resources = "/Font << /F1 %d 0 R >>" % font
        kids.append(add(("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Contents %d 0 R /Resources << %s >> >>"
                         % (w, h, content, resources)).encode()))
    catalog = "<< /Type /Catalog /Pages 2 0 R"
    if outline:
        catalog += " /Outlines %d 0 R" % _outline_objs(outline, kids, objs, loop)
    objs[0] = (catalog + " >>").encode()
    objs[1] = ("<< /Type /Pages /Kids [%s] /Count %d >>" % (" ".join(f"{k} 0 R" for k in kids), len(kids))).encode()
    _write(path, objs)


def three_page_pdf(path: Path, *, two_images: bool = False) -> None:
    """1 ページ目＝画像だけ・2 ページ目＝空・3 ページ目＝文字だけ、の PDF を直接組む。`two_images` は 1 ページ目に別の画像をもう 1 枚置く。"""
    objs: list[bytes] = [b"", b""]

    def add(body: bytes) -> int:
        objs.append(body)
        return len(objs)

    def stream(data: bytes, head: bytes = b"") -> bytes:
        return b"<< " + head + b"/Length %d >>\nstream\n" % len(data) + data + b"\nendstream"

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    pixels = zlib.compress(bytes((x * 3 + y * 5) % 256 for y in range(64) for x in range(96)))
    image = add(stream(pixels, b"/Type /XObject /Subtype /Image /Width 96 /Height 64 /ColorSpace /DeviceGray "
                               b"/BitsPerComponent 8 /Filter /FlateDecode "))
    pixels2 = zlib.compress(bytes((x * 7 + y * 2) % 256 for y in range(64) for x in range(96)))
    image2 = add(stream(pixels2, b"/Type /XObject /Subtype /Image /Width 96 /Height 64 /ColorSpace /DeviceGray "
                                 b"/BitsPerComponent 8 /Filter /FlateDecode "))
    first = b"q 200 0 0 140 50 30 cm /Im1 Do Q" + (b"\nq 40 0 0 30 250 160 cm /Im2 Do Q" if two_images else b"")
    contents = [
        add(stream(first)),
        add(stream(b"")),
        add(stream(b"BT /F1 12 Tf 20 150 Td (TEXT LAYER PAGE) Tj ET")),
    ]
    xobjects = f"/Im1 {image} 0 R" + (f" /Im2 {image2} 0 R" if two_images else "")
    resources = [f"/XObject << {xobjects} >>", "", f"/Font << /F1 {font} 0 R >>"]
    pages = [add((
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Contents {content} 0 R "
        f"/Resources << {resource} >> >>"
    ).encode()) for content, resource in zip(contents, resources)]
    objs[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objs[1] = ("<< /Type /Pages /Kids [%s] /Count %d >>" % (" ".join(f"{p} 0 R" for p in pages), len(pages))).encode()
    _write(path, objs)
