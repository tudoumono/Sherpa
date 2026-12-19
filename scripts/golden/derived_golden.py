#!/usr/bin/env python3
"""部品 `sherpa.ingest.derived` の派生物（md・rag・ir）と各関数の戻り値の期待値（ゴールデン）を作り直す／コミット間で比べる道具。

凍結した入力（tests/unit/goldens/derived/input/）を部品 `derived` に通し、ケースごとに正規化して比べる:

    scripts/golden/derived_golden.py --write               # tests/unit/goldens/derived/ の期待値を作り直す
    scripts/golden/derived_golden.py --diff <git-ref>      # <git-ref> の部品 derived と今の作業ツリーの部品 derived を、所要時間以外は伏せずに比べる
    scripts/golden/derived_golden.py --diff main --case a_first_build --max-rows 20 --unified
    scripts/golden/derived_golden.py --make-input          # 凍結した入力を今の生成器で作り直す（通常は不要）

  --case  ケース名（複数指定可・省略時は全部）。 --unified  違うファイルの unified diff も出す。
  終了コード: --diff は差分 0 なら 0・あれば 1・実行できなければ 2。
試験: tests/unit/test_derived_golden.py
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "unit"))
sys.path.insert(0, str(ROOT))
import _derived_golden as dg  # noqa: E402


def _png(w: int, h: int, rgb: tuple) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _pdf(path: Path, text: str, image: bool = False) -> None:
    """本文 1 行（と画像 1 枚）を持つ 1 ページの PDF を直接組む。"""
    objs: list[bytes] = [b"", b""]

    def add(body: bytes) -> int:
        objs.append(body)
        return len(objs)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    res = f"/Font << /F1 {font} 0 R >>"
    body = f"BT /F1 12 Tf 20 150 Td ({text}) Tj ET".encode("latin-1")
    if image:
        pix = zlib.compress(bytes(range(64)))
        img = add(b"<< /Type /XObject /Subtype /Image /Width 8 /Height 8 /ColorSpace /DeviceGray /BitsPerComponent 8 "
                  b"/Filter /FlateDecode /Length %d >>\nstream\n" % len(pix) + pix + b"\nendstream")
        res += f" /XObject << /Im1 {img} 0 R >>"
        body += b"\nq 60 0 0 60 100 20 cm /Im1 Do Q"
    content = add(b"<< /Length %d >>\nstream\n" % len(body) + body + b"\nendstream")
    page = add(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Contents {content} 0 R /Resources << {res} >> >>".encode())
    objs[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objs[1] = f"<< /Type /Pages /Kids [{page} 0 R] /Count 1 >>".encode()
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, o in enumerate(objs, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))


def _make_input() -> int:
    """架空の docx・xlsx・pptx・PDF・PNG と、差し替え用・パスワード付きの入力を `input/` に作る。"""
    import docx
    import openpyxl
    import pptx
    from docx.shared import Inches
    from openpyxl.chart import BarChart, Reference
    from openpyxl.comments import Comment
    from openpyxl.styles import Font
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.util import Inches as PI
    from pypdf import PdfReader, PdfWriter
    shutil.rmtree(dg.INPUT_DIR, ignore_errors=True)
    w, rep, enc = dg.INPUT_DIR / "world", dg.INPUT_DIR / "replace", dg.INPUT_DIR / "encrypted"
    for d in (w / "設計", w / "画面", rep / "設計", enc):
        d.mkdir(parents=True)
    png = w / "画面" / "画面イメージ.png"
    png.write_bytes(_png(32, 24, (200, 60, 60)))

    def make_docx(path: Path, lead: str) -> None:
        d = docx.Document()
        d.add_heading("注文受付の運用手順", 1)
        p = d.add_paragraph(lead)
        p.add_run("廃止された手順の記述").font.strike = True
        p.add_run("太字の強調").bold = True
        d.add_heading("手順", 2)
        for i in range(1, 4):
            d.add_paragraph(f"項目 ITM-00{i} の確認を行う。", style="List Number")
        tb = d.add_table(rows=3, cols=3)
        tb.style = "Table Grid"
        for r, row in enumerate([("項目", "内容", "備考"), ("JOB-0042", "月初バッチ", "要確認"), ("JOB-0043", "月末バッチ", "")]):
            for c, v in enumerate(row):
                tb.cell(r, c).text = v
        tb.cell(1, 1).merge(tb.cell(1, 2))
        d.add_picture(str(png), width=Inches(1))
        d.add_paragraph("エラー番号 ERR-1001 が出た場合は再実行する。")
        d.save(path)
    make_docx(w / "設計" / "受注手順書.docx", "この手順書は架空のサンプルです。処理番号 JOB-0042 を月初に実行します。")
    make_docx(rep / "設計" / "受注手順書.docx", "改訂後の手順書です。処理番号 JOB-0099 を月末に実行します。")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "受注一覧"
    ws.append(["受注番号", "品目", "数量", "単価", "金額"])
    for i in range(1, 9):
        ws.append([f"ORD-{i:04d}", f"ITM-{i % 3 + 1:03d}", i * 3, 100 + i * 5, f"=C{i + 1}*D{i + 1}"])
    ws["A1"].font = Font(bold=True)
    ws["B3"].font = Font(strike=True)
    ws["A2"].comment = Comment("確認済み", "担当")
    ws.merge_cells("G1:H1")
    ws["G1"] = "集計"
    ch = BarChart()
    ch.title = "数量"
    ch.add_data(Reference(ws, min_col=3, min_row=1, max_row=9), titles_from_data=True)
    ws.add_chart(ch, "J2")
    w2 = wb.create_sheet("区分")
    w2.append(["区分コード", "名称"])
    w2.append(["A", "確定"])
    w2.append(["B", "保留"])
    w2.sheet_state = "hidden"
    wb.save(w / "設計" / "受注一覧.xlsx")

    pr = pptx.Presentation()
    s = pr.slides.add_slide(pr.slide_layouts[5])
    s.shapes.title.text = "月次処理の流れ"
    s.shapes.add_textbox(PI(0.5), PI(1.5), PI(4), PI(1)).text_frame.text = "受注取込 JOB-0042"
    s.shapes.add_shape(MSO_SHAPE.RIGHT_ARROW, PI(5), PI(1.5), PI(2), PI(1)).text_frame.text = "次へ"
    t = s.shapes.add_table(2, 2, PI(0.5), PI(3), PI(4), PI(1)).table
    for (r, c), v in {(0, 0): "名前", (0, 1): "値", (1, 0): "件数", (1, 1): "10"}.items():
        t.cell(r, c).text = v
    s.shapes.add_picture(str(png), PI(6), PI(3), PI(1))
    s.notes_slide.notes_text_frame.text = "発表者用メモ"
    pr.save(w / "設計" / "月次説明.pptx")

    _pdf(w / "設計" / "運用メモ.pdf", "Monthly batch JOB-0042 runs on the first business day. Error ERR-1001 means rerun.")
    _pdf(w / "設計" / "画面付きメモ.pdf", "Screen sample BODYTEXT-ALPHA-9137", image=True)

    _pdf(enc / "暗号付き.pdf", "Secret body text")
    wr = PdfWriter(clone_from=PdfReader(str(enc / "暗号付き.pdf")))
    wr.encrypt("user-pw-for-test", owner_password="owner-pw-for-test")
    with open(enc / "暗号付き.pdf", "wb") as f:
        wr.write(f)
    from test_encrypted_sources_and_asset_skip import _cfb  # 暗号化 OOXML の外形（OLE）を組む既存の補助
    (enc / "暗号付き.docx").write_bytes(_cfb({"EncryptionInfo": b"\x04\0\x04\0", "EncryptedPackage": b"x" * 64}))
    size = sum(p.stat().st_size for p in dg.INPUT_DIR.rglob("*") if p.is_file())
    print(f"input: {size} bytes")
    return 0


def _dump(repo: Path, out: Path, cases: list[str], base: Path) -> None:
    """子プロセス側: `repo` の sherpa で各ケースを作り、所要時間以外は伏せない結果（本文つき）を JSON に書く。"""
    sys.path.insert(0, str(repo))
    import sherpa
    if Path(sherpa.__file__).resolve().parents[1] != repo.resolve():
        raise SystemExit(f"sherpa が {repo} から読まれていません: {sherpa.__file__}")
    try:
        result = dg.run_all(base, redact="volatile", with_text=True, only=set(cases))
    except Exception as e:
        result = {c: {"error": f"{type(e).__name__}: {e}"} for c in cases}
    out.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


def _run_side(repo: Path, cases: list[str], tmp: Path, tag: str) -> dict:
    out = tmp / f"{tag}.json"
    base = tmp / "run"
    shutil.rmtree(base, ignore_errors=True)
    env = dict(os.environ, PYTHONPATH=str(repo))
    subprocess.run([sys.executable, str(Path(__file__).resolve()), "--_dump", str(repo), str(out), str(base), *cases],
                   cwd=repo, env=env, check=True)
    return json.loads(out.read_text(encoding="utf-8"))


def _write(cases: list[str]) -> int:
    with tempfile.TemporaryDirectory(prefix="derived-golden-") as t:
        snaps = dg.run_all(Path(t), redact=True, only=set(cases))
    for name in cases:
        dg.write_golden(name, snaps[name])
        print(f"{name}: sha256={dg.digest(snaps[name])[:12]} files={len(snaps[name].get('files', {}))}")
    return 0


def _diff(ref: str, cases: list[str], max_rows: int, unified: bool) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="derived-golden-diff-"))
    wt = tmp / "wt-old"
    try:
        subprocess.run(["git", "-C", str(ROOT), "worktree", "add", "--detach", "-q", str(wt), ref], check=True)
        old = _run_side(wt, cases, tmp, "old")
        new = _run_side(ROOT, cases, tmp, "new")
    except subprocess.CalledProcessError as e:
        print(f"実行できません: {e}", file=sys.stderr)
        return 2
    finally:
        subprocess.run(["git", "-C", str(ROOT), "worktree", "remove", "--force", str(wt)], check=False,
                       stderr=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(ROOT), "worktree", "prune"], check=False)
    differing = errors = 0
    for case in cases:
        o, n = old.get(case, {}), new.get(case, {})
        if "error" in o or "error" in n or not o or not n:
            errors += 1
            print(f"!! {case}: 実行エラー old={o.get('error')} new={n.get('error')}")
        elif dg.digest(o) == dg.digest(n):
            print(f"== {case}: 同じ")
        else:
            differing += 1
            print(f"-- {case}: 違う（sha256 {dg.digest(o)[:12]} -> {dg.digest(n)[:12]}）")
            for row in dg.diff_rows(o, n, max_rows):
                print("   " + row)
            if unified:
                ot, nt = o.get("texts", {}), n.get("texts", {})
                for rel in sorted(set(ot) | set(nt)):
                    if ot.get(rel) != nt.get(rel):
                        sys.stdout.writelines(difflib.unified_diff(
                            (ot.get(rel) or "").splitlines(True), (nt.get(rel) or "").splitlines(True),
                            f"old/{rel}", f"new/{rel}", n=1))
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n比べたケース: {len(cases)} / 違いあり: {differing} / 実行エラー: {errors}")
    if not differing and not errors:
        print("差はありません")
    return 2 if errors else (1 if differing else 0)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--make-input", action="store_true")
    ap.add_argument("--diff", metavar="GIT_REF")
    ap.add_argument("--case", action="append")
    ap.add_argument("--max-rows", type=int, default=20)
    ap.add_argument("--unified", action="store_true")
    ap.add_argument("--_dump", nargs="+", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a._dump:
        _dump(Path(a._dump[0]), Path(a._dump[1]), a._dump[3:], Path(a._dump[2]))
        return 0
    cases = a.case or list(dg.CASES)
    if a.make_input:
        return _make_input()
    if a.write:
        return _write(cases)
    if a.diff:
        return _diff(a.diff, cases, a.max_rows, a.unified)
    ap.error("--write・--diff・--make-input のどれかを指定してください")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
