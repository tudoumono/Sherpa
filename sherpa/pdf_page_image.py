"""PDF の 1 ページ（または一部の領域）・複数のページを並べた縮小一覧を PNG に描いて、その資料の派生物の場所へ置く（pypdfium2・追加の依存なし）。
設計: docs/design/interfaces.md「MCP の道具」

呼び出し元（`parts/read/kb_tools/original.py`）が doc_id の解決（範囲・秘匿・symlink・層）と、検査済みの原本を開いた fd の受け渡しを済ませる。
このモジュールは範囲・秘匿判定を知らない。描画は子プロセスで行う（時間切れは子を止める）。

- 置き場所: `{derived_rag_dir}/{doc_id}.pages/`。ファイル名は `p{ページ}.{原本 sha256 の先頭16桁}.d{dpi}.{領域}.{描画の版}.png`。
  原本が変われば sha が変わり別の名前になる（古い画像は返さず、次の描画時に消す）。
- 上限: 解像度 `DPI_MAX`・最長辺 `MAX_SIDE`・画素数 `MAX_PIXELS`（超えたら縮小して `downscaled`）・時間 `TIMEOUT_SEC`・メモリ・PNG の大きさ。1 回 1 ページ。
- 縮小一覧: 決まった大きさのコマを `SHEET_COLS` 列で左上から並べ、コマの上に物理ページの番号を数字で描く。名前・上限・片付けはページの画像と同じ決まり。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import struct
import subprocess
import sys
import uuid
import zlib
from pathlib import Path

from . import derived_suffixes

RENDER_VERSION = "v1"
DPI_DEFAULT = 150
DPI_MIN = 36
DPI_MAX = 200
MAX_SIDE = 4000
MAX_PIXELS = 8_000_000
TIMEOUT_SEC = 30
MAX_PNG_BYTES = 10 * 1024 * 1024
CACHE_KEEP_MAX = 100
_MEM_LIMIT_BYTES = 4 * 1024 ** 3
_TMP_STALE_SEC = 600
_META_KEY = b"sherpa-pdf-page"
_NAME_RE = re.compile(r"^p(\d{4,})\.([0-9a-f]{16})\.d\d+\.[a-z0-9-]+\.v\d+\.png$")
_REPO_ROOT = Path(__file__).resolve().parents[1]
SHEET_COLS = 4
SHEET_PAGES_DEFAULT, SHEET_PAGES_MIN, SHEET_PAGES_MAX = 12, 4, 24
SHEET_CELL_WIDTH_DEFAULT, SHEET_CELL_WIDTH_MIN, SHEET_CELL_WIDTH_MAX = 400, 120, 800
SHEET_BAND = 24   # コマの上の、ページ番号を描く帯の高さ
SHEET_GAP = 8
_SHEET_BACKGROUND = 0xDD
_DIGIT_SCALE = 3
_DIGITS = {  # 0〜9 の点の形（5 × 7・上の行から）
    "0": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00010", "00100", "01000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("00110", "01000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00010", "01100"),
}


class RenderError(Exception):
    """描画できなかった理由（`code` は固定の短い識別子・`str(e)` は利用者向けの文）。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def parse_region(raw) -> tuple[float, float, float, float] | None:
    """ページ内の相対座標（0〜1・左上が原点）の矩形 `[x0, y0, x1, y1]` を検証して返す。None・空は全面。不正は `RenderError`。"""
    if raw is None or raw == [] or raw == "":
        return None
    if not isinstance(raw, (list, tuple)) or len(raw) != 4 or any(
            isinstance(v, bool) or not isinstance(v, (int, float)) for v in raw):
        raise RenderError("bad_region", "region は [x0, y0, x1, y1]（ページ内の相対座標 0〜1）で指定してください")
    x0, y0, x1, y1 = (round(min(1.0, max(0.0, float(v))), 4) for v in raw)
    if x1 - x0 < 0.02 or y1 - y0 < 0.02:
        raise RenderError("bad_region", "region が狭すぎます（x0<x1・y0<y1 で幅・高さとも 0.02 以上）")
    if (x0, y0, x1, y1) == (0.0, 0.0, 1.0, 1.0):
        return None
    return x0, y0, x1, y1


def clamp_dpi(raw) -> tuple[int, bool]:
    """解像度を `DPI_MIN`〜`DPI_MAX` に収める。戻り値 `(dpi, 上限・下限で丸めたか)`。数値でなければ `RenderError`。"""
    if raw is None:
        return DPI_DEFAULT, False
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise RenderError("bad_dpi", "dpi は数値で指定してください")
    dpi = round(raw)
    clamped = min(DPI_MAX, max(DPI_MIN, dpi))
    return clamped, clamped != dpi


def _region_tag(region) -> str:
    if region is None:
        return "full"
    return "r" + "-".join(f"{round(v * 10000):04d}" for v in region)


def cache_name(page: int, sha16: str, dpi: int, region) -> str:
    return f"p{page:04d}.{sha16}.d{dpi}.{_region_tag(region)}.{RENDER_VERSION}.png"


def sheet_cache_name(first_page: int, sha16: str, cell_width: int, layout) -> str:
    """縮小一覧の PNG の名前。`layout`（並べるページと並べ方・JSON にできる値）が違えば別の名前になる。
    守ること: 名前は `_NAME_RE` に合わせる（合わない名前は片付けが触らず、古い 1 枚が残り続ける）。"""
    tag = hashlib.sha256(json.dumps(layout, separators=(",", ":")).encode("ascii")).hexdigest()[:12]
    return f"p{first_page:04d}.{sha16}.d{cell_width}.sheet-{tag}.{RENDER_VERSION}.png"


def sheet_layout(count: int, cell_width: int) -> dict:
    """`count` ページを並べる 1 枚の形（`cols`・`rows`・`cell`＝コマの幅と高さ・`width`・`height`・`downscaled`）。
    コマは A4 縦の比。最長辺 `MAX_SIDE`・画素数 `MAX_PIXELS` を超えるときは、収まるまでコマを縮める（`downscaled`）。"""
    cols = min(SHEET_COLS, max(count, 1))
    rows = math.ceil(max(count, 1) / cols)
    cell_w = cell_width
    while True:
        cell_h = round(cell_w * 297 / 210)
        width = cols * cell_w + (cols + 1) * SHEET_GAP
        height = rows * (SHEET_BAND + cell_h) + (rows + 1) * SHEET_GAP
        if (max(width, height) <= MAX_SIDE and width * height <= MAX_PIXELS) or cell_w <= 16:
            return {"cols": cols, "rows": rows, "cell": [cell_w, cell_h], "width": width, "height": height,
                    "downscaled": cell_w < cell_width}
        cell_w -= max(1, cell_w // 50)


def sha256_of(f) -> str:
    """開いた原本の sha256（16進）。読み取り位置は先頭へ戻す。"""
    h = hashlib.sha256()
    f.seek(0)
    for chunk in iter(lambda: f.read(1024 * 1024), b""):
        h.update(chunk)
    f.seek(0)
    return h.hexdigest()


def pages_dir(rag_root: Path, doc_id: str) -> Path:
    """`{rag_root}/{doc_id}.pages/` を返す（無ければ最後の 1 階層だけ作る）。途中の階層が無い（取り込み前）・symlink・派生ルートの外は `RenderError`。"""
    try:
        rr = Path(rag_root).resolve()
    except OSError:
        raise RenderError("derived_missing", "派生領域を開けません") from None
    if not rr.is_dir():
        raise RenderError("derived_missing", "この資料フォルダの派生領域がありません（取り込み前）")
    parts = (doc_id + derived_suffixes.PAGES).split("/")
    cur = rr
    for i, part in enumerate(parts):
        cur = cur / part
        last = i == len(parts) - 1
        if cur.is_symlink():
            raise RenderError("unsafe_path", "派生領域の置き場に symlink があるため描画しません")
        if not cur.exists():
            if not last:
                raise RenderError("derived_missing", "この資料の派生領域がありません（取り込み前）")
            try:
                cur.mkdir()
            except FileExistsError:
                pass
            except OSError:
                raise RenderError("write_failed", "画像の置き場を作れません") from None
        if not cur.is_dir():
            raise RenderError("unsafe_path", "派生領域の置き場が不正です")
    try:
        real = cur.resolve()
    except OSError:
        raise RenderError("unsafe_path", "派生領域の置き場が不正です") from None
    if real != rr.joinpath(*parts) or not real.is_relative_to(rr):
        raise RenderError("unsafe_path", "派生領域の外には書きません")
    return real


def _read_png_meta(path: Path) -> dict | None:
    """自分が書いた PNG の IHDR と埋め込みの描画情報を読む。読めない・別物は None。"""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_PNG_BYTES:
            return None
        with open(path, "rb") as fh:
            head = fh.read(65536)
    except OSError:
        return None
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos, out = 8, {}
    while pos + 8 <= len(head):
        ln, typ = struct.unpack(">I4s", head[pos:pos + 8])
        body = head[pos + 8:pos + 8 + ln]
        if len(body) < ln:
            break
        if typ == b"IHDR":
            out["width"], out["height"] = struct.unpack(">II", body[:8])
        elif typ == b"tEXt" and body.startswith(_META_KEY + b"\0"):
            try:
                out["meta"] = json.loads(body[len(_META_KEY) + 1:].decode("ascii"))
            except ValueError:
                return None
        elif typ == b"IDAT":
            break
        pos += 12 + ln
    return out if "width" in out and isinstance(out.get("meta"), dict) else None


def _tidy(directory: Path, keep: Path, sha16: str) -> None:
    """古い原本の画像・取り残した一時ファイル・多すぎる分（古い順）を消す。自分の命名規則に合うものだけを触る。"""
    import time
    try:
        entries = [p for p in directory.iterdir() if not p.is_symlink() and p.is_file()]
    except OSError:
        return
    now = time.time()
    mine = []
    for p in entries:
        try:
            if p.name.startswith(".tmp-"):
                if now - p.stat().st_mtime > _TMP_STALE_SEC:
                    p.unlink()
                continue
            m = _NAME_RE.match(p.name)
            if not m or p == keep:
                continue
            if m.group(2) != sha16:
                p.unlink()
            else:
                mine.append((p.stat().st_mtime, p))
        except OSError:
            continue
    if len(mine) + 1 > CACHE_KEEP_MAX:
        for _mt, p in sorted(mine)[:len(mine) + 1 - CACHE_KEEP_MAX]:
            try:
                p.unlink()
            except OSError:
                pass


def render(f, *, rag_root: Path, doc_id: str, page: int, region, dpi: int) -> dict:
    """検査済みの原本 `f`（開いた binary file）の `page`（物理ページ・1 始まり）を描く。同じ条件の画像があれば使い回す。
    戻り値は `path`（絶対パス）・`width`・`height`・`dpi`（実際）・`rotation`（ページの /Rotate）・`total_pages`・`printed_page`・`region`・`downscaled`・`cache`（hit／miss）・`size_bytes`。
    失敗は `RenderError`。`f` は閉じない。
    """
    sha16 = sha256_of(f)[:16]
    directory = pages_dir(rag_root, doc_id)
    final = directory / cache_name(page, sha16, dpi, region)
    meta = _read_png_meta(final)
    if meta and meta["meta"].get("sha16") == sha16 and meta["meta"].get("page") == page:
        m = meta["meta"]
        return {"path": str(final), "width": meta["width"], "height": meta["height"], "dpi": m.get("dpi", dpi),
                "rotation": m.get("rotation", 0), "total_pages": m.get("total"), "printed_page": m.get("printed"),
                "region": list(region) if region else None, "downscaled": bool(m.get("downscaled")),
                "cache": "hit", "size_bytes": final.stat().st_size}
    cmd = ["--page", str(page), "--dpi", str(dpi), "--sha16", sha16,
           "--region", ",".join(str(v) for v in region) if region else ""]
    res, size = _run_child(f, directory, final, cmd, "dpi を下げるか region で絞る")
    _tidy(directory, final, sha16)
    return {"path": str(final), "width": res["width"], "height": res["height"], "dpi": res["dpi"],
            "rotation": res["rotation"], "total_pages": res["total"], "printed_page": res.get("printed"),
            "region": list(region) if region else None, "downscaled": bool(res.get("downscaled")),
            "cache": "miss", "size_bytes": size}


def _run_child(f, directory: Path, final: Path, args: list[str], hint: str, mode: tuple[str, ...] = ()) -> tuple[dict, int]:
    """子プロセスに描かせ、確かめた PNG を `final` へ置く。戻り値は `(子の返事, PNG のバイト数)`。失敗は `RenderError`（一時ファイルは残さない）。"""
    tmp = directory / f".tmp-{uuid.uuid4().hex}.png"
    cmd = [sys.executable, "-m", "sherpa.pdf_page_image", *mode, "--fd", str(f.fileno()), "--out", str(tmp), *args]
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": str(_REPO_ROOT),
           "PYTHONDONTWRITEBYTECODE": "1", "LANG": os.environ.get("LANG", "C.UTF-8")}
    try:
        try:
            cp = subprocess.run(cmd, pass_fds=(f.fileno(),), env=env, capture_output=True, timeout=TIMEOUT_SEC, check=False)
        except subprocess.TimeoutExpired:
            raise RenderError("render_timeout", f"描画が {TIMEOUT_SEC} 秒を超えたため止めました（{hint}）") from None
        except OSError:
            raise RenderError("render_failed", "描画の処理を起動できませんでした") from None
        try:
            res = json.loads(cp.stdout.decode("utf-8") or "{}")
        except ValueError:
            res = {}
        if not res.get("ok"):
            if res.get("code"):
                raise RenderError(res["code"], res.get("message") or "描画できませんでした")
            raise RenderError("render_failed", "描画に失敗しました（PDF が壊れているか、描画の資源上限を超えました）")
        try:
            size = tmp.stat().st_size
        except OSError:
            raise RenderError("render_failed", "描画に失敗しました") from None
        if size <= 0 or size > MAX_PNG_BYTES:
            raise RenderError("too_large", f"画像が大きすぎます（{hint}）")
        if _read_png_meta(tmp) is None:
            raise RenderError("render_failed", "描画に失敗しました")
        try:
            os.replace(tmp, final)
        except OSError:
            raise RenderError("write_failed", "画像を置けませんでした") from None
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return res, size


def render_sheet(f, *, rag_root: Path, doc_id: str, pages: list[int], cell_width: int) -> dict:
    """検査済みの原本 `f`（開いた binary file）の `pages`（物理ページ・1 始まり・昇順）を並べた縮小一覧を 1 枚描く。同じ並びの画像があれば使い回す。
    戻り値は `path`（絶対パス）・`width`・`height`・`total_pages`・`cols`・`rows`・`cell`（コマの幅と高さ）・`downscaled`・`cache`（hit／miss）・`size_bytes`。
    失敗は `RenderError`。`f` は閉じない。
    """
    sha16 = sha256_of(f)[:16]
    directory = pages_dir(rag_root, doc_id)
    layout = sheet_layout(len(pages), cell_width)
    final = directory / sheet_cache_name(pages[0], sha16, layout["cell"][0],
                                         [pages, layout["cols"], *layout["cell"], SHEET_BAND, SHEET_GAP])
    out = {"path": str(final), "cols": layout["cols"], "rows": layout["rows"], "cell": layout["cell"],
           "downscaled": layout["downscaled"]}
    meta = _read_png_meta(final)
    if meta and meta["meta"].get("sha16") == sha16 and meta["meta"].get("sheet") == pages:
        return {**out, "width": meta["width"], "height": meta["height"], "total_pages": meta["meta"].get("total"),
                "cache": "hit", "size_bytes": final.stat().st_size}
    cmd = ["--pages", ",".join(str(no) for no in pages), "--cell-width", str(cell_width), "--sha16", sha16]
    res, size = _run_child(f, directory, final, cmd, "pages を減らして呼び直す", mode=("sheet",))
    _tidy(directory, final, sha16)
    return {**out, "width": res["width"], "height": res["height"], "total_pages": res["total"],
            "cache": "miss", "size_bytes": size}


# ---- 子プロセス（`python -m sherpa.pdf_page_image`）----

def _png_chunk(typ: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + typ + body + struct.pack(">I", zlib.crc32(typ + body) & 0xFFFFFFFF)


def _write_png(path: str, w: int, h: int, stride: int, buffer, meta: dict) -> None:
    """RGB（1 画素 3 バイト・1 行 `stride` バイト）のバッファを PNG にして書く（Pillow に依存しない）。"""
    buf = memoryview(buffer).cast("B")
    comp = zlib.compressobj(6)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o644)
    with os.fdopen(fd, "wb") as out:
        out.write(b"\x89PNG\r\n\x1a\n")
        out.write(_png_chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)))
        out.write(_png_chunk(b"tEXt", _META_KEY + b"\0" + json.dumps(meta, ensure_ascii=True).encode("ascii")))
        pending = bytearray()
        for y in range(h):
            pending += b"\x00"
            pending += buf[y * stride:y * stride + w * 3]
            if len(pending) > 1 << 20:
                out.write(_png_chunk(b"IDAT", comp.compress(bytes(pending))))
                pending.clear()
        out.write(_png_chunk(b"IDAT", comp.compress(bytes(pending)) + comp.flush()))
        out.write(_png_chunk(b"IEND", b""))


def _fail(code: str, message: str) -> int:
    sys.stdout.write(json.dumps({"ok": False, "code": code, "message": message}, ensure_ascii=False))
    return 0


def _limit_child() -> None:
    """子プロセスのメモリと CPU 時間に上限を付ける（付けられない環境では何もしない）。"""
    try:
        import resource
        for lim, val in ((resource.RLIMIT_AS, _MEM_LIMIT_BYTES), (resource.RLIMIT_CPU, TIMEOUT_SEC + 5)):
            try:
                resource.setrlimit(lim, (val, val))
            except (ValueError, OSError):
                pass
    except ImportError:
        pass


def _draw_number(canvas: bytearray, stride: int, height: int, x: int, y: int, number: int) -> None:
    """`canvas`（RGB・1 行 `stride` バイト）の (x, y) を左上にして、`number` を黒い数字で描く（はみ出す分は描かない）。"""
    width = stride // 3
    for ch in str(number):
        for gy, bits in enumerate(_DIGITS[ch]):
            for gx, bit in enumerate(bits):
                px = x + gx * _DIGIT_SCALE
                if bit != "1" or px < 0 or px + _DIGIT_SCALE > width:
                    continue
                for py in range(y + gy * _DIGIT_SCALE, y + (gy + 1) * _DIGIT_SCALE):
                    if 0 <= py < height:
                        canvas[py * stride + px * 3:py * stride + (px + _DIGIT_SCALE) * 3] = bytes(_DIGIT_SCALE * 3)
        x += 6 * _DIGIT_SCALE


def _draw_sheet_cell(canvas: bytearray, stride: int, height: int, pg, x: int, y: int, cell: list[int], number: int) -> None:
    """コマ 1 つを描く。(x, y) を左上にして、番号の帯と、その下にコマの中に収めたページを置く。"""
    cell_w, cell_h = cell
    _draw_number(canvas, stride, height, x + 2, y + (SHEET_BAND - 7 * _DIGIT_SCALE) // 2, number)
    page_w, page_h = pg.get_size()
    scale = min(cell_w / page_w, cell_h / page_h) * 0.999
    bitmap = pg.render(scale=scale, rev_byteorder=True, fill_color=(255, 255, 255, 255))
    try:
        w, h = min(bitmap.width, cell_w), min(bitmap.height, cell_h)
        left, top = x + (cell_w - w) // 2, y + SHEET_BAND + (cell_h - h) // 2
        src = memoryview(bitmap.buffer).cast("B")
        for row in range(h):
            dst = (top + row) * stride + left * 3
            canvas[dst:dst + w * 3] = src[row * bitmap.stride:row * bitmap.stride + w * 3]
    finally:
        bitmap.close()


def _child_sheet(argv: list[str]) -> int:
    """縮小一覧を描く子プロセス。① 上限を付ける ② PDF を開く ③ ページを 1 つずつ小さく描いて 1 枚へ写す ④ PNG に書く。"""
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--fd", type=int, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--pages", required=True)
    ap.add_argument("--cell-width", type=int, required=True)
    ap.add_argument("--sha16", required=True)
    a = ap.parse_args(argv)
    _limit_child()
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return _fail("render_unavailable", "PDF を描く部品（pypdfium2）がありません")
    pages = [int(v) for v in a.pages.split(",")]
    f = os.fdopen(a.fd, "rb", closefd=False)
    try:
        try:
            pdf = pdfium.PdfDocument(f)
        except Exception:
            return _fail("open_failed", "PDF を開けませんでした（壊れている、またはパスワード付きです）")
        total = len(pdf)
        bad = next((no for no in pages if no < 1 or no > total), None)
        if bad is not None:
            return _fail("page_out_of_range", f"ページ {bad} はありません（全 {total} ページ）")
        layout = sheet_layout(len(pages), a.cell_width)
        stride = layout["width"] * 3
        canvas = bytearray([_SHEET_BACKGROUND]) * (stride * layout["height"])
        for i, no in enumerate(pages):
            x = SHEET_GAP + (i % layout["cols"]) * (layout["cell"][0] + SHEET_GAP)
            y = SHEET_GAP + (i // layout["cols"]) * (SHEET_BAND + layout["cell"][1] + SHEET_GAP)
            pg = pdf[no - 1]
            try:
                _draw_sheet_cell(canvas, stride, layout["height"], pg, x, y, layout["cell"], no)
            finally:
                pg.close()
        meta = {"sha16": a.sha16, "sheet": pages, "total": total, "cols": layout["cols"], "rows": layout["rows"],
                "cell": layout["cell"], "v": RENDER_VERSION}
        _write_png(a.out, layout["width"], layout["height"], stride, canvas, meta)
    except MemoryError:
        return _fail("too_large", "メモリ上限を超えました（pages を減らして呼び直す）")
    except Exception:
        return _fail("render_failed", "描画に失敗しました")
    sys.stdout.write(json.dumps({"ok": True, "width": layout["width"], "height": layout["height"], "total": total},
                                ensure_ascii=False))
    return 0


def _child(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--fd", type=int, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--page", type=int, required=True)
    ap.add_argument("--dpi", type=int, required=True)
    ap.add_argument("--sha16", required=True)
    ap.add_argument("--region", default="")
    a = ap.parse_args(argv)
    _limit_child()
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return _fail("render_unavailable", "PDF を描く部品（pypdfium2）がありません")
    region = tuple(float(v) for v in a.region.split(",")) if a.region else None
    f = os.fdopen(a.fd, "rb", closefd=False)
    try:
        try:
            pdf = pdfium.PdfDocument(f)
        except Exception:
            return _fail("open_failed", "PDF を開けませんでした（壊れている、またはパスワード付きです）")
        total = len(pdf)
        if a.page < 1 or a.page > total:
            return _fail("page_out_of_range", f"ページ {a.page} はありません（全 {total} ページ）")
        pg = pdf[a.page - 1]
        try:
            width, height = pg.get_size()
            rotation = pg.get_rotation()
            x0, y0, x1, y1 = region or (0.0, 0.0, 1.0, 1.0)
            scale = a.dpi / 72.0
            px_w, px_h = (x1 - x0) * width * scale, (y1 - y0) * height * scale
            shrink = min(1.0, MAX_SIDE / max(px_w, px_h) * 0.999, math.sqrt(MAX_PIXELS / (px_w * px_h)) * 0.999)
            scale *= shrink
            crop = (x0 * width, (1 - y1) * height, (1 - x1) * width, y0 * height)
            bitmap = pg.render(scale=scale, crop=crop, rev_byteorder=True, fill_color=(255, 255, 255, 255))
            try:
                printed = pdf.get_page_label(a.page - 1) or None
            except Exception:
                printed = None
            eff_dpi = round(a.dpi * shrink, 1)
            meta = {"sha16": a.sha16, "page": a.page, "total": total, "rotation": rotation, "printed": printed,
                    "dpi": eff_dpi, "downscaled": shrink < 1.0, "v": RENDER_VERSION}
            try:
                _write_png(a.out, bitmap.width, bitmap.height, bitmap.stride, bitmap.buffer, meta)
                out = {"ok": True, "width": bitmap.width, "height": bitmap.height, **{k: meta[k] for k in
                       ("dpi", "rotation", "total", "printed", "downscaled")}}
            finally:
                bitmap.close()
        finally:
            pg.close()
    except MemoryError:
        return _fail("too_large", "メモリ上限を超えました（dpi を下げるか region で絞る）")
    except Exception:
        return _fail("render_failed", "描画に失敗しました")
    sys.stdout.write(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(_child_sheet(sys.argv[2:]) if sys.argv[1:2] == ["sheet"] else _child(sys.argv[1:]))
