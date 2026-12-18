#!/usr/bin/env python3
"""取り込みの負荷を測るための架空の資料一式（Office・PDF・画像・ソース・テキスト・旧形式）を、件数と配合と seed から決定的に作る。

出力は `--out DIR` の下に 3 つ:
- `corpus/` … 資料一式（トップフォルダが複数）。名前はすべて架空。
- `manifest.json` … 種類ごと・拡張子ごとの件数と合計バイト、全件で検索できる既知の語と、その語を持つ件数、全体の digest。
  `--ocr-mark` のときは、画像の中だけに描いた OCR の語（`ocr_mark`）と、その語を持つ件数（`ocr_expected`）・資料ごとの画像の数も。
- `files.tsv` … 1 行 1 ファイル（相対パス・種類・番号・バイト・sha256）。更新の場面で同じ種類・番号のファイルを作り直すのに使う。
同じ seed・件数・配合・ライブラリの版なら同じバイト列になる（旧形式は soffice の変換なので対象外）。
実行: `python scripts/bench/gen_office_corpus.py --out /tmp/corpus-1k --files 1000`
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
import zlib
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

MARK = "ingestloadmark"          # 文字を持つ全部の資料に入れる既知の語（全文検索で当たる件数を数える）
DIFF_MARK = "ingestdiffmark"     # 更新の場面で書き換えた資料だけに入れる語
OCR_MARK = "QZOCRMARK"           # `--ocr-mark` のとき画像の中だけに描く語（文字の層には入れない）
OCR_DIFF_MARK = "QZOCRDIFF"      # `--ocr-mark` で書き換えた資料の画像だけに、回の番号を付けて描く語
FIXED_TIME = b"2000-01-01T00:00:00Z"
ZIP_TIME = (2000, 1, 1, 0, 0, 0)

DEFAULT_MIX = {"docx": 18, "xlsx": 14, "pptx": 8, "pdf": 12, "pdf_big": 0.3, "pdf_scan": 4,
               "png": 5, "jpg": 4, "source": 25, "text": 9.7}
KIND_FILE = {"docx": ("手順書", ".docx"), "xlsx": ("一覧表", ".xlsx"), "pptx": ("説明資料", ".pptx"),
             "pdf": ("報告書", ".pdf"), "pdf_big": ("大型報告書", ".pdf"), "pdf_scan": ("スキャン", ".pdf"),
             "png": ("画面写し", ".png"), "jpg": ("現場写真", ".jpg"), "text": ("メモ", ".txt")}
SEARCHABLE = frozenset({"docx", "xlsx", "pptx", "pdf", "pdf_big", "text", "legacy"})
DIFF_KINDS = ("docx", "xlsx", "pptx", "pdf", "text")
TOPS = ("業務システムA", "業務システムB", "共通基盤", "運用資料")
AREAS = ("01_要件", "02_設計", "03_試験", "04_運用", "05_議事録")
LEAF_SIZE = 150
LEGACY_DIR = "運用資料/06_旧資料"
LEGACY_KINDS = (("docx", "doc", "旧形式手順書"), ("xlsx", "xls", "旧形式一覧表"), ("pptx", "ppt", "旧形式説明資料"))
SOFFICE_CANDIDATES = ("/opt/homebrew/bin/soffice", "/usr/bin/soffice", "/usr/local/bin/soffice",
                      "/Applications/LibreOffice.app/Contents/MacOS/soffice")

JA = ("本処理は月次の締めで使用する。", "入力は前日分の取引明細とする。", "異常時は運用手順に従い再実行する。",
      "項目の桁数は共通定義に従う。", "税率は税率表から取得する。", "出力帳票は翌営業日に配信する。",
      "手数料は区分ごとに計算する。", "この処理は夜間の一括処理から起動される。", "変更時は関連する処理の影響を確認する。",
      "入力の確認でエラーの行は読み飛ばす。", "記録には処理件数とエラー件数を出す。", "台帳は日次で更新する。",
      "承認は課長が行う。", "画面の表示項目は設計書の一覧に従う。", "試験は結合試験の観点表で確認する。",
      "障害の連絡は当番が受ける。", "保存期間は七年とする。", "月末は処理量が増えるため開始を早める。")
TITLES = ("受注管理", "請求処理", "在庫照会", "出荷指示", "顧客台帳", "売上集計", "支払管理", "勤怠集計", "設備点検", "契約更新")
SECTIONS = ("概要", "前提条件", "処理の流れ", "入出力", "エラー処理", "運用", "補足", "変更履歴")
COLS = ("番号", "区分", "名称", "数量", "単価", "金額", "状態", "備考")
WORDS = ("order", "invoice", "ledger", "batch", "account", "status", "amount", "record", "report", "monthly", "daily",
         "customer", "product", "shipment", "payment", "review", "approval", "process", "update", "schedule")


# ---------------------------------------------------------------------------
# 計画（件数の割り振り・置き場）
# ---------------------------------------------------------------------------

def parse_mix(text: str | None) -> dict:
    """`docx=20,xlsx=10` を既定の配合に上書きする（0 でその種類を作らない）。知らない種類は ValueError。"""
    mix = dict(DEFAULT_MIX)
    for part in (text or "").split(","):
        if not part.strip():
            continue
        key, _, val = part.partition("=")
        key = key.strip()
        if key not in DEFAULT_MIX:
            raise ValueError(f"知らない種類です: {key}（{', '.join(DEFAULT_MIX)}）")
        mix[key] = float(val)
    return {k: v for k, v in mix.items() if v > 0}


def split_counts(files: int, mix: dict) -> dict:
    """件数を配合の比で割り振る（端数は大きい順・同じなら種類の名前順）。合計は必ず `files`。"""
    total = sum(mix.values())
    exact = {k: files * w / total for k, w in mix.items()}
    counts = {k: int(v) for k, v in exact.items()}
    rest = files - sum(counts.values())
    for k in sorted(exact, key=lambda k: (-(exact[k] - counts[k]), k))[:rest]:
        counts[k] += 1
    return counts


def plan_files(counts: dict, seed: int) -> list[tuple[str, int, str]]:
    """ソース以外の (種類, 番号, 相対パス) の並び。トップフォルダ・領域・150 件ごとの葉のフォルダへ順に配る。"""
    tasks = [(kind, i) for kind in sorted(counts) if kind != "source" for i in range(counts[kind])]
    random.Random(f"{seed}:plan").shuffle(tasks)
    out = []
    for n, (kind, i) in enumerate(tasks):
        top, area = TOPS[n % len(TOPS)], AREAS[(n // len(TOPS)) % len(AREAS)]
        leaf = n // (len(TOPS) * len(AREAS) * LEAF_SIZE)
        prefix, ext = KIND_FILE[kind]
        out.append((kind, i, f"{top}/{area}/{leaf:03d}/{prefix}_{i:06d}{ext}"))
    return out


def source_split(n: int) -> dict:
    """ソースの件数を `gen_corpus.py` の引数（プログラム・共通定義・ジョブ・設計書 MD）に割る。4 件未満は作らない。"""
    if n < 4:
        return {}
    copybooks, jobs = max(1, n // 10), max(1, n // 10)
    programs = max(1, n // 2)
    return {"programs": programs, "copybooks": copybooks, "jobs": jobs, "docs": max(0, n - programs - copybooks - jobs)}


# ---------------------------------------------------------------------------
# 中身（画像・PDF・Office・テキスト）
# ---------------------------------------------------------------------------

def _rng(seed: int, kind: str, idx: int, variant: int) -> random.Random:
    return random.Random(f"{seed}:{kind}:{idx}:{variant}")


def _ja(rng: random.Random, n: int) -> str:
    return "".join(rng.choice(JA) for _ in range(n))


def _mark_line(idx: int, variant: int) -> str:
    return f"確認用の語 {MARK} 番号 {idx}" + (f" 更新 {DIFF_MARK} 第{variant}回" if variant else "")


def ocr_diff_mark(variant: int) -> str:
    """書き換えた回 `variant` の資料の画像だけに描く語。"""
    return f"{OCR_DIFF_MARK}{variant}"


def _stamp(idx: int, variant: int, on: bool) -> tuple[int, str | None] | None:
    """画像に描く OCR の語の指定（番号・書き換えた回の語）。`on` でなければ描かない。"""
    return (idx, ocr_diff_mark(variant) if variant else None) if on else None


def ocr_stamp(img, idx: int, extra: str | None = None) -> None:
    """画像の左下に白地で OCR の語と番号（`extra` があればその下に `extra`）を大きく描く（乱数を使わない＝ほかの中身を変えない）。"""
    from PIL import ImageDraw, ImageFont
    w, h = img.size
    size = max(24, min(w, h) // 8)
    font = ImageFont.load_default(size=size)
    x, y = size // 2, h - size * (3 if extra is None else 4)
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, y - size // 2, min(w - 1, x + size * (7 if extra is None else 8)), h - 1), fill=(255, 255, 255))
    draw.text((x, y), OCR_MARK, fill=(0, 0, 0), font=font)
    draw.text((x, y + size + size // 3), f"NO {idx:05d}", fill=(0, 0, 0), font=font)
    if extra is not None:
        draw.text((x, y + 2 * (size + size // 3)), extra, fill=(0, 0, 0), font=font)


def picture(rng: random.Random, w: int, h: int, label: str, photo: bool = False,
            ocr: tuple[int, str | None] | None = None) -> bytes:
    """図形と短い英数字の入った画像（`photo` は濃淡のある JPEG・それ以外は画面の写しに似た PNG）。`ocr` は描く OCR の語の指定（`_stamp`）。"""
    from PIL import Image, ImageDraw
    if photo:
        img = Image.linear_gradient("L").resize((w, h)).convert("RGB")
    else:
        img = Image.new("RGB", (w, h), tuple(rng.randint(200, 255) for _ in range(3)))
    draw = ImageDraw.Draw(img)
    for _ in range(rng.randint(6, 24)):
        x0, y0 = rng.randrange(w), rng.randrange(h)
        box = (x0, y0, min(w - 1, x0 + rng.randint(10, w // 3)), min(h - 1, y0 + rng.randint(8, h // 4)))
        color = tuple(rng.randint(0, 255) for _ in range(3))
        (draw.ellipse if rng.random() < 0.3 else draw.rectangle)(box, fill=color)
    for row in range(rng.randint(3, 12)):
        draw.text((10, 10 + row * 18), f"{label} {rng.choice(WORDS)} {rng.randint(0, 99999)}", fill=(0, 0, 0))
    if ocr is not None:
        ocr_stamp(img, *ocr)
    buf = io.BytesIO()
    if photo:
        img.save(buf, "JPEG", quality=85)
    else:
        img.save(buf, "PNG")
    return buf.getvalue()


def _image_count(rng: random.Random, kind: str) -> int:
    r = rng.random()
    if kind == "xlsx":
        return 0 if r < 0.75 else rng.randint(1, 3) if r < 0.95 else rng.randint(20, 40)
    if kind == "docx":
        return 0 if r < 0.7 else rng.randint(1, 4) if r < 0.95 else rng.randint(5, 12)
    return 0 if r < 0.5 else rng.randint(1, 6)


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def pdf_bytes(pages: list[tuple[list[str], list[tuple[bytes, int, int]]]]) -> bytes:
    """ページごとの (英数字の行, JPEG の画像 (バイト・幅・高さ)) から PDF 1.4 を組み立てる（日時など揺れる情報を持たない）。"""
    objs: list[bytes | None] = [None, None, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for lines, images in pages:
        xobj, ops = [], []
        for k, (data, w, h) in enumerate(images):
            head = b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceRGB " \
                   b"/BitsPerComponent 8 /Filter /DCTDecode /Length %d >>\nstream\n" % (w, h, len(data))
            objs.append(head + data + b"\nendstream")
            xobj.append(f"/Im{k} {len(objs)} 0 R")
            iw, ih = (495, 700) if not lines else (240, 180)
            ops.append(f"q {iw} 0 0 {ih} 50 {60 + k % 3 * 10} cm /Im{k} Do Q")
        if lines:
            ops.append("BT /F1 10 Tf 50 800 Td 13 TL " + " ".join(f"({_pdf_escape(t)}) Tj T*" for t in lines) + " ET")
        raw = zlib.compress("\n".join(ops).encode("latin-1"), 6)
        objs.append(b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(raw) + raw + b"\nendstream")
        res = f"<< /Font << /F1 3 0 R >> /XObject << {' '.join(xobj)} >> >>"
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources {res} /Contents {len(objs)} 0 R >>".encode())
        kids.append(len(objs))
    objs[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>".encode()
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for n, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % off for off in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


def _pdf_text(rng: random.Random, idx: int, variant: int, n_pages: int, image_every: int) -> bytes:
    pages = []
    for p in range(n_pages):
        lines = [" ".join(rng.choice(WORDS) for _ in range(rng.randint(6, 12))) for _ in range(rng.randint(30, 55))]
        if p == 0:
            lines.insert(0, f"report {idx} {MARK}" + (f" {DIFF_MARK} {variant}" if variant else ""))
        images = []
        if image_every and p % image_every == image_every - 1:
            images.append((picture(rng, 480, 360, f"P{idx}-{p}", photo=True), 480, 360))
        pages.append((lines, images))
    return pdf_bytes(pages)


def _scan_page(rng: random.Random, label: str, ocr: tuple[int, str | None] | None = None) -> bytes:
    """文字の層の無いページの画像（行に見える濃い帯を並べた JPEG）。"""
    from PIL import Image, ImageDraw
    w, h = 827, 1169
    img = Image.new("RGB", (w, h), (246, 244, 238))
    draw = ImageDraw.Draw(img)
    y = 80
    while y < h - 80:
        x = 70
        while x < w - 90:
            seg = rng.randint(12, 70)
            draw.rectangle((x, y, min(w - 70, x + seg), y + 9), fill=(40, 40, 48))
            x += seg + rng.randint(6, 14)
        y += rng.randint(22, 30)
    draw.text((70, 30), label, fill=(0, 0, 0))
    if ocr is not None:
        ocr_stamp(img, *ocr)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=80)
    return buf.getvalue()


def normalize_zip(path: Path) -> None:
    """Office の ZIP を、日時（各項目の時刻と docProps/core.xml の作成・更新日時）を固定した形で書き直す。"""
    with zipfile.ZipFile(path) as z:
        items = [(i, z.read(i.filename)) for i in z.infolist()]
    tmp = path.with_name(path.name + ".norm")
    with zipfile.ZipFile(tmp, "w") as out:
        for info, data in items:
            if info.filename == "docProps/core.xml":
                data = re.sub(rb"(<dcterms:(created|modified)[^>]*>)[^<]*(</dcterms:\2>)",
                              rb"\g<1>" + FIXED_TIME + rb"\g<3>", data)
            zi = zipfile.ZipInfo(info.filename, date_time=ZIP_TIME)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = info.external_attr
            out.writestr(zi, data)
    os.replace(tmp, path)


def _docx(path: Path, rng: random.Random, idx: int, variant: int, ocr: bool = False) -> int:
    import docx
    from docx.shared import Inches
    d = docx.Document()
    d.add_heading(f"{rng.choice(TITLES)} 手順書 {idx}", 1)
    for k in range(rng.choice((8, 20, 40, 80, 160))):
        if k % 15 == 0:
            d.add_heading(f"{k // 15 + 1}. {rng.choice(SECTIONS)}", 2)
        d.add_paragraph(_ja(rng, rng.randint(1, 4)))
    d.add_paragraph(_mark_line(idx, variant))
    if rng.random() < 0.4:
        rows = rng.randint(3, 30)
        table = d.add_table(rows=rows, cols=4)
        for r in range(rows):
            for c in range(4):
                table.cell(r, c).text = COLS[c] if r == 0 else f"{rng.choice(TITLES)}{rng.randint(1, 999)}"
    n = _image_count(rng, "docx")
    for k in range(n):
        d.add_picture(io.BytesIO(picture(rng, 640, 480, f"D{idx}-{k}", ocr=_stamp(idx, variant, ocr))), width=Inches(4))
    d.save(str(path))
    return n


def _xlsx(path: Path, rng: random.Random, idx: int, variant: int, ocr: bool = False) -> int:
    import openpyxl
    from openpyxl.drawing.image import Image as XLImage
    wb = openpyxl.Workbook()
    for s in range(1 if rng.random() < 0.7 else rng.randint(2, 4)):
        ws = wb.active if s == 0 else wb.create_sheet()
        ws.title = f"{rng.choice(TITLES)}{s + 1}"
        ws.append(list(COLS))
        for r in range(rng.choice((20, 50, 100, 300, 1000, 3000))):
            ws.append([f"NO-{idx:06d}-{r:05d}", rng.choice(("A", "B", "C")), rng.choice(TITLES), rng.randint(1, 500),
                       rng.randint(100, 99999), rng.randint(1000, 9999999), rng.choice(("確定", "保留", "取消")),
                       rng.choice(JA) if r % 7 == 0 else None])
    wb.active.append([_mark_line(idx, variant)])
    n = _image_count(rng, "xlsx")
    for k in range(n):
        wb.active.add_image(XLImage(io.BytesIO(picture(rng, 480, 360, f"X{idx}-{k}", ocr=_stamp(idx, variant, ocr)))),
                            f"J{2 + k * 20}")
    wb.save(str(path))
    return n


def _pptx(path: Path, rng: random.Random, idx: int, variant: int, ocr: bool = False) -> int:
    from pptx import Presentation
    from pptx.util import Inches
    prs = Presentation()
    n_slides = rng.choice((3, 8, 15, 30))
    images = _image_count(rng, "pptx")
    for s in range(n_slides):
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = f"{rng.choice(TITLES)} {rng.choice(SECTIONS)} {s + 1}"
        body = slide.placeholders[1].text_frame
        body.text = _mark_line(idx, variant) if s == 0 else _ja(rng, 1)
        for _ in range(rng.randint(2, 6)):
            body.add_paragraph().text = _ja(rng, 1)
        if s < images:
            slide.shapes.add_picture(io.BytesIO(picture(rng, 640, 480, f"S{idx}-{s}", ocr=_stamp(idx, variant, ocr))),
                                     Inches(5), Inches(3), width=Inches(4))
    prs.save(str(path))
    return min(images, n_slides)


def build_file(kind: str, idx: int, seed: int, path: Path, variant: int = 0, big_pages: tuple[int, int] = (200, 400),
               ocr_mark: bool = False) -> int:
    """種類・番号・seed で決まる 1 ファイルを `path` に書く。`variant` が 1 以上なら更新の語を足した別の中身になる。
    `ocr_mark` なら画像だけの PDF・PNG・JPEG・Office に貼った画像に OCR の語（`variant` が 1 以上なら回の語も）を描く。
    OCR の語を描いた画像の数を返す。"""
    rng = _rng(seed, kind, idx, variant)
    ocr = _stamp(idx, variant, ocr_mark)
    stamped = 0
    if kind in ("docx", "xlsx", "pptx"):
        n = {"docx": _docx, "xlsx": _xlsx, "pptx": _pptx}[kind](path, rng, idx, variant, ocr_mark)
        stamped = n if ocr_mark else 0
        normalize_zip(path)
    elif kind == "pdf":
        path.write_bytes(_pdf_text(rng, idx, variant, rng.randint(1, 12), 0))
    elif kind == "pdf_big":
        path.write_bytes(_pdf_text(rng, idx, variant, rng.randint(*big_pages), 10))
    elif kind == "pdf_scan":
        pages = [([], [(_scan_page(rng, f"SCAN {idx}-{p}", ocr), 827, 1169)]) for p in range(rng.randint(1, 4))]
        path.write_bytes(pdf_bytes(pages))
        stamped = len(pages) if ocr_mark else 0
    elif kind in ("png", "jpg"):
        path.write_bytes(picture(rng, 1280, 800, f"IMG {idx}", photo=kind == "jpg", ocr=ocr))
        stamped = 1 if ocr_mark else 0
    elif kind == "text":
        lines = [_ja(rng, rng.randint(1, 3)) for _ in range(rng.choice((20, 60, 200, 400)))]
        path.write_text("\n".join([_mark_line(idx, variant), *lines]) + "\n", encoding="utf-8")
    else:
        raise ValueError(f"知らない種類です: {kind}")
    return stamped


# ---------------------------------------------------------------------------
# 作る（並列）・ソース・旧形式・明細
# ---------------------------------------------------------------------------

def _file_row(path: Path, rel: str, kind: str, idx: int) -> tuple:
    data = path.read_bytes()
    return rel, kind, idx, len(data), hashlib.sha256(data).hexdigest()


def _task(args: tuple) -> tuple[tuple, int]:
    kind, idx, rel, corpus, seed, big, ocr_mark = args
    path = Path(corpus) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    stamped = build_file(kind, idx, seed, path, 0, big, ocr_mark)
    return _file_row(path, rel, kind, idx), stamped


def _gen_sources(corpus: Path, n: int, seed: int) -> list[tuple]:
    """`gen_corpus.py`（COBOL・共通定義・JCL・設計書 MD）を一時の置き場に作り、トップフォルダごと `corpus` へ移す。"""
    split = source_split(n)
    if not split:
        return []
    with tempfile.TemporaryDirectory(prefix="gen-src-") as tmp:
        argv = [sys.executable, str(Path(__file__).with_name("gen_corpus.py")), "--out", tmp, "--seed", str(seed),
                "--questions", "0"] + [x for k, v in split.items() for x in (f"--{k}", str(v))]
        subprocess.run(argv, check=True, capture_output=True, text=True)
        rows = []
        for top in sorted(p for p in Path(tmp).iterdir() if p.is_dir()):
            shutil.move(str(top), str(corpus / top.name))
            for f in sorted(p for p in (corpus / top.name).rglob("*") if p.is_file()):
                rel = f.relative_to(corpus).as_posix()
                rows.append(_file_row(f, rel, "design_md" if f.suffix == ".md" else "source", -1))
    return rows


def find_soffice() -> str | None:
    found = shutil.which("soffice")
    return found or next((p for p in SOFFICE_CANDIDATES if os.access(p, os.X_OK)), None)


def _gen_legacy(corpus: Path, n: int, seed: int, soffice: str) -> tuple[list[tuple], str | None]:
    """docx・xlsx・pptx を作って soffice で .doc・.xls・.ppt へ変換し、`LEGACY_DIR` に置く。失敗の理由があれば返す。"""
    rows, why = [], None
    dest = corpus / LEGACY_DIR
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="gen-legacy-") as tmp:
        work = Path(tmp)
        for k, (src_kind, ext, prefix) in enumerate(LEGACY_KINDS):
            names = []
            for i in range(k, n, len(LEGACY_KINDS)):
                src = work / f"{prefix}_{i:06d}.{src_kind}"
                build_file(src_kind, 900000 + i, seed, src)
                names.append(str(src))
            if not names:
                continue
            argv = [soffice, "--headless", "--norestore", f"-env:UserInstallation=file://{work / 'profile'}",
                    "--convert-to", ext, "--outdir", str(work / ext), *names]
            done = subprocess.run(argv, capture_output=True, text=True, timeout=600, check=False)
            if done.returncode != 0:
                why = f"soffice の変換が終了コード {done.returncode} で終わりました: {(done.stderr or '')[-200:]}"
            for out in sorted((work / ext).glob(f"*.{ext}")):
                target = dest / out.name
                shutil.move(str(out), str(target))
                rows.append(_file_row(target, target.relative_to(corpus).as_posix(), "legacy", -1))
    return rows, why


def summarize(rows: list[tuple]) -> dict:
    """明細の行から、種類ごと・拡張子ごとの件数と合計バイト、全体、既知の語を持つ件数、digest を出す。"""
    kinds: dict = {}
    exts: dict = {}
    for rel, kind, _idx, size, _sha in rows:
        for table, key in ((kinds, kind), (exts, Path(rel).suffix.lower() or "(なし)")):
            slot = table.setdefault(key, {"files": 0, "bytes": 0})
            slot["files"] += 1
            slot["bytes"] += size
    digest = hashlib.sha256("\n".join(f"{r[0]}\t{r[4]}" for r in sorted(rows)).encode("utf-8")).hexdigest()
    return {"kinds": dict(sorted(kinds.items())), "ext": dict(sorted(exts.items())),
            "total": {"files": len(rows), "bytes": sum(r[3] for r in rows)},
            "mark": MARK, "diff_mark": DIFF_MARK,
            "searchable_expected": sum(1 for r in rows if r[1] in SEARCHABLE), "digest": digest}


def _libs() -> dict:
    from importlib import metadata
    out = {"python": sys.version.split()[0]}
    for name in ("python-docx", "openpyxl", "python-pptx", "pillow"):
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            out[name] = None
    return out


def ocr_summary(made: list[tuple[tuple, int]]) -> dict:
    """OCR の語を描いた資料の件数（種類ごと・合計）と画像の数（合計・資料ごと）。"""
    files = [row for row, stamped in made if stamped]
    kinds: dict = {}
    for row in files:
        kinds[row[1]] = kinds.get(row[1], 0) + 1
    return {"ocr_mark": OCR_MARK, "ocr_expected": len(files), "ocr_files": dict(sorted(kinds.items())),
            "ocr_images": sum(stamped for _row, stamped in made),
            "ocr_images_by_file": {row[0]: stamped for row, stamped in sorted(made) if stamped}}


def generate(out: Path, files: int, mix: dict, seed: int, jobs: int, legacy: int, big_pages: tuple[int, int],
             ocr_mark: bool = False) -> dict:
    """資料一式・明細・1 行 1 ファイルの表を作り、明細を返す。"""
    corpus = out / "corpus"
    corpus.mkdir(parents=True)
    counts = split_counts(files, mix)
    tasks = [(kind, i, rel, str(corpus), seed, big_pages, ocr_mark) for kind, i, rel in plan_files(counts, seed)]
    with ProcessPoolExecutor(max_workers=jobs) as ex:
        made = list(ex.map(_task, tasks, chunksize=8))
    rows = [row for row, _stamped in made]
    rows += _gen_sources(corpus, counts.get("source", 0), seed)
    soffice = find_soffice() if legacy > 0 else None
    legacy_info: dict = {"requested": legacy, "soffice": soffice}
    if legacy > 0 and soffice:
        lrows, why = _gen_legacy(corpus, legacy, seed, soffice)
        rows += lrows
        legacy_info.update(made=len(lrows), problem=why)
    elif legacy > 0:
        legacy_info["skipped"] = "soffice が見つからないため旧形式は作りませんでした"
    rows.sort()
    with open(out / "files.tsv", "w", encoding="utf-8") as f:
        f.write("rel\tkind\tidx\tbytes\tsha256\n")
        f.writelines("\t".join(map(str, r)) + "\n" for r in rows)
    manifest = {"generator": "scripts/bench/gen_office_corpus.py", "seed": seed, "files_requested": files,
                "mix": mix, "counts_planned": counts, "tops": list(TOPS), "big_pdf_pages": list(big_pages),
                "legacy": legacy_info, "libs": _libs(), **summarize(rows)}
    if ocr_mark:
        manifest.update(ocr_summary(made))
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return manifest


def read_files_tsv(path: Path) -> list[dict]:
    """`files.tsv` を行の辞書にする（更新の場面が書き換える資料を選ぶのに使う）。"""
    lines = path.read_text(encoding="utf-8").splitlines()
    keys = lines[0].split("\t")
    return [dict(zip(keys, line.split("\t"))) for line in lines[1:] if line]


def _args(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="取り込みの負荷を測る架空の資料一式を作る（seed 固定で決定的）")
    ap.add_argument("--out", required=True, help="出力のフォルダ（corpus/・manifest.json・files.tsv を作る）")
    ap.add_argument("--files", type=int, default=1000, help="ファイルの数（旧形式は別に足す）")
    ap.add_argument("--mix", default="", help="配合の上書き（例 docx=20,pdf_scan=0）。既定: "
                    + ",".join(f"{k}={v:g}" for k, v in DEFAULT_MIX.items()))
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--jobs", type=int, default=min(8, os.cpu_count() or 1), help="並列に作るプロセスの数")
    ap.add_argument("--legacy", type=int, default=6, help="旧形式（.doc・.xls・.ppt）の数（soffice があるときだけ）")
    ap.add_argument("--big-pages", default="200-400", help="大きい PDF のページ数の範囲")
    ap.add_argument("--ocr-mark", action="store_true", help="画像の中だけに OCR の語を描く（OCR を動かした測定用）")
    ap.add_argument("--force", action="store_true", help="既にある corpus/ を消して作り直す")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    args = _args(argv)
    out = Path(os.path.realpath(args.out))
    if (out / "corpus").exists():
        if not args.force:
            print(f"[NG ] {out / 'corpus'} が既にあります（--force で作り直す）")
            return 1
        shutil.rmtree(out / "corpus")
    lo, _, hi = args.big_pages.partition("-")
    manifest = generate(out, args.files, parse_mix(args.mix), args.seed, max(1, args.jobs), args.legacy,
                        (int(lo), int(hi or lo)), args.ocr_mark)
    total = manifest["total"]
    print(f"作りました: {total['files']} 件・{total['bytes'] / 1e6:.1f} MB（{out}）")
    for kind, v in manifest["kinds"].items():
        print(f"  {kind:10s} {v['files']:>7} 件 {v['bytes'] / 1e6:>9.1f} MB")
    if args.ocr_mark:
        print(f"  OCR の語 {OCR_MARK} を画像に描いた資料: {manifest['ocr_expected']} 件（画像 {manifest['ocr_images']} 枚）")
    if manifest["legacy"].get("skipped") or manifest["legacy"].get("problem"):
        print(f"  旧形式: {manifest['legacy'].get('skipped') or manifest['legacy'].get('problem')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
