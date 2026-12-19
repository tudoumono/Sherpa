#!/usr/bin/env python3
"""rag.md と断片（chunk の JSON 行）の大きさを、<git-ref> の sherpa と今の作業ツリーの sherpa で比べる。

Excel の図形の文字をセルの行・表の注記に添えたときの膨らみの確かめに使う（原本は両方とも今の作業ツリーの fixtures/ を使う）:

    scripts/bench/rag_size_compare.py <git-ref>                          # fixtures/ の .xlsx 全部
    scripts/bench/rag_size_compare.py <git-ref> --case fixtures/eval/xlsx_shape_overlay/inputs/SHAPE-OVERLAY.xlsx

  終了コード: 比べられたら 0・実行できなければ 2。
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "golden"))
import render_golden  # noqa: E402


def _sizes(out: Path, index: int) -> tuple[int, int]:
    md, chunks = out / f"{index}.md", out / f"{index}.jsonl"
    return (md.stat().st_size if md.is_file() else 0, chunks.stat().st_size if chunks.is_file() else 0)


def _percent(old: int, new: int) -> str:
    return f"{(new - old) / old * 100:+.1f}%" if old else "-"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ref")
    ap.add_argument("--case", action="append")
    args = ap.parse_args(argv)
    cases = args.case or [case for case in render_golden.rg.fixture_cases() if case.endswith(".xlsx")]
    tmp = Path(tempfile.mkdtemp(prefix="rag-size-"))
    wt = tmp / "wt-old"
    try:
        subprocess.run(["git", "-C", str(ROOT), "worktree", "add", "--detach", "-q", str(wt), args.ref], check=True)
        render_golden._run_side(wt, cases, tmp / "old")
        render_golden._run_side(ROOT, cases, tmp / "new")
    except subprocess.CalledProcessError as e:
        print(f"実行できません: {e}", file=sys.stderr)
        return 2
    finally:
        subprocess.run(["git", "-C", str(ROOT), "worktree", "remove", "--force", str(wt)], check=False,
                       stderr=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(ROOT), "worktree", "prune"], check=False)
    totals = [0, 0, 0, 0]
    print("原本\trag.md（前→後）\t断片（前→後）")
    for index, case in enumerate(cases):
        (old_md, old_chunks), (new_md, new_chunks) = _sizes(tmp / "old", index), _sizes(tmp / "new", index)
        for i, value in enumerate((old_md, new_md, old_chunks, new_chunks)):
            totals[i] += value
        if (old_md, old_chunks) != (new_md, new_chunks):
            print(f"{case}\t{old_md}→{new_md}（{_percent(old_md, new_md)}）"
                  f"\t{old_chunks}→{new_chunks}（{_percent(old_chunks, new_chunks)}）")
    print(f"合計（{len(cases)} 件）\t{totals[0]}→{totals[1]}（{_percent(totals[0], totals[1])}）"
          f"\t{totals[2]}→{totals[3]}（{_percent(totals[2], totals[3])}）")
    shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
