#!/usr/bin/env python3
"""`es.build.index_world`・検索が ES へ送る中身の期待値（ゴールデン）を作り直す／コミット間で比べる道具。

偽の ES（tests/unit/_es_golden.py）に対して資料フォルダを索引し、受けた要求を正規化して比べる:

    scripts/golden/es_golden.py --write               # tests/unit/goldens/es_bulk/ の期待値を作り直す（署名は伏せ字）
    scripts/golden/es_golden.py --diff <git-ref>      # <git-ref> の ES の部品と今の作業ツリーの ES の部品を、署名も生のまま比べる
    scripts/golden/es_golden.py --diff main --case v1.plain --max-rows 20
    scripts/golden/es_golden.py --make-input          # 凍結した入力（tests/unit/goldens/es_bulk/input/）を今の生成器で作り直す

  --case  `<資料フォルダ>.<plain|embed>` か `search`（複数指定可・省略時は全部）。
  終了コード: --diff は差分 0 なら 0・あれば 1・実行できなければ 2。
入力（rag の経路）は --make-input が、架空の xlsx・docx を `evidence.extract` → `rag_render.api.render` に通して
`input/rag/` に書く（試験のたびには生成器を通さない）。本文だけの文書は `input/world/` に手で置いた固定の文書。
試験: tests/unit/test_es_bulk_golden.py
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "unit"))
sys.path.insert(0, str(ROOT))
import _es_golden as eg  # noqa: E402


def _make_input() -> int:
    """架空の xlsx・docx から rag.md と rag_chunks.jsonl（平文）を作って `input/rag/` に置く。"""
    import docx
    import openpyxl
    from sherpa.ingest import evidence; from sherpa.ingest.derived import evidence_build; from sherpa.ingest.rag_render import api
    rag = eg.INPUT_DIR / "rag"
    shutil.rmtree(rag, ignore_errors=True)
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "受注一覧"
        ws.append(["受注番号", "品目コード", "数量", "単価", "状態"])
        for i in range(1, 46):
            ws.append([f"ORD-{i:04d}", f"ITM-{(i % 7) + 1:03d}", i * 3, 100 + i * 5, "確定" if i % 4 else "保留"])
        wb.save(tmp / "受注一覧.xlsx")
        d = docx.Document()
        d.add_heading("サンプル運用手順書", 1)
        d.add_paragraph("この手順書は架空のサンプルです。処理番号 JOB-0042 を月初に実行します。")
        d.add_heading("手順", 2)
        for i in range(1, 6):
            d.add_paragraph(f"手順{i}: 項目 ITM-00{i} の確認を行い、結果を記録する。")
        d.add_heading("注意事項", 2)
        d.add_paragraph("エラー番号 ERR-1001 が出た場合は再実行する。")
        tb = d.add_table(rows=3, cols=2)
        for r, (a, b) in enumerate([("項目", "内容"), ("JOB-0042", "月初バッチ"), ("JOB-0043", "月末バッチ")]):
            tb.cell(r, 0).text, tb.cell(r, 1).text = a, b
        d.save(tmp / "運用手順書.docx")
        for name in ("受注一覧.xlsx", "運用手順書.docx"):
            rel = f"設計/{name}"
            r = api.render(evidence.extract(tmp / name), source_name=rel)
            out = rag / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            Path(str(out) + ".rag.md").write_text(evidence_build._stamp_rule_only_rag_markdown(r.markdown), encoding="utf-8")
            Path(str(out) + ".rag_chunks.jsonl").write_text(
                "".join(json.dumps(c, ensure_ascii=False, sort_keys=True) + "\n" for c in r.chunks), encoding="utf-8")
            print(f"{rel}: chunks={len(r.chunks)}")
    return 0


def _dump(repo: Path, out: Path, cases: list[str]) -> None:
    """子プロセス側: `repo` の sherpa で各ケースを索引し、生の（署名を伏せない）結果を JSON に書く。"""
    sys.path.insert(0, str(repo))
    import sherpa
    if Path(sherpa.__file__).resolve().parents[1] != repo.resolve():
        raise SystemExit(f"sherpa が {repo} から読まれていません: {sherpa.__file__}")
    result = {}
    for case in cases:
        try:
            result[case] = eg.compute(case, redact=False)
        except Exception as e:
            result[case] = {"error": f"{type(e).__name__}: {e}"}
    out.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


def _run_side(repo: Path, cases: list[str], tmp: Path, tag: str) -> dict:
    out = tmp / f"{tag}.json"
    env = dict(os.environ, PYTHONPATH=str(repo))
    subprocess.run([sys.executable, str(Path(__file__).resolve()), "--_dump", str(repo), str(out), *cases],
                   cwd=repo, env=env, check=True)
    return json.loads(out.read_text(encoding="utf-8"))


def _write(cases: list[str]) -> int:
    for name in cases:
        snap = eg.compute(name)
        eg.write_golden(name, snap)
        print(f"{name}: sha256={eg.digest(snap)[:12]}")
    return 0


def _diff(ref: str, cases: list[str], max_rows: int) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="es-golden-diff-"))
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
        shutil.rmtree(tmp, ignore_errors=True)
    differing = errors = 0
    for case in cases:
        o, n = old[case], new[case]
        if (isinstance(o, dict) and "error" in o) or (isinstance(n, dict) and "error" in n):
            errors += 1
            print(f"!! {case}: 実行エラー old={o.get('error')} new={n.get('error')}")
        elif eg.digest(o) == eg.digest(n):
            print(f"== {case}: 同じ")
        else:
            differing += 1
            print(f"-- {case}: 違う（sha256 {eg.digest(o)[:12]} -> {eg.digest(n)[:12]}）")
            for row in eg.diff_rows(o, n, max_rows):
                print("   " + row)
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
    ap.add_argument("--max-rows", type=int, default=10)
    ap.add_argument("--_dump", nargs="+", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a._dump:
        _dump(Path(a._dump[0]), Path(a._dump[1]), a._dump[2:])
        return 0
    cases = a.case or eg.golden_names()
    if a.make_input:
        return _make_input()
    if a.write:
        return _write(cases)
    if a.diff:
        return _diff(a.diff, cases, a.max_rows)
    ap.error("--write・--diff・--make-input のどれかを指定してください")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
