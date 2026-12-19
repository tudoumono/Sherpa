#!/usr/bin/env python3
"""外部のサービスに触れない関数の出力の期待値（ゴールデン）を作り直す／コミット間で比べる道具。

関数とケースは `tests/unit/_function_golden.py` の `FUNCTIONS` と、関数ごとの `tests/unit/_function_golden_cases_<名前>.py`:

    scripts/golden/function_golden.py --write                          # tests/unit/goldens/functions/ の期待値を作り直す
    scripts/golden/function_golden.py --diff <git-ref>                 # <git-ref> の木と今の作業ツリーの出力を比べる
    scripts/golden/function_golden.py --diff main --case select_tests --case folder_tree_build/defaults

  --case  関数の名前か「関数/ケース」（複数指定可・省略時は全部）。 --max-rows  違うケースごとに出す差分の行数の上限。
  --diff のケースは今の作業ツリーのものを両方の木で流す（足したケースを古いコードで確かめられる）。
  終了コード: --diff は差分 0 なら 0・あれば 1・実行できなければ 2。
試験: tests/unit/test_function_golden.py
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


def _prepare(repo: Path) -> None:
    """`repo` の sherpa・scripts を先に読み、ケースは今の作業ツリーから読む形に sys.path を組む。"""
    sys.path[:0] = [str(repo), str(ROOT / "tests" / "unit"), str(ROOT / "tests")]


def _selected(fg, wanted: list[str] | None) -> dict[str, list[str]] | None:
    """`--case` の指定 → {関数: [ケース]}。知らない名前があれば None。"""
    picked: dict[str, list[str]] = {}
    for item in wanted or list(fg.FUNCTIONS):
        func, _, case = item.partition("/")
        if func not in fg.FUNCTIONS:
            return None
        names = fg.case_names(func)
        if case and case not in names:
            return None
        bucket = picked.setdefault(func, [])
        bucket.extend(c for c in ([case] if case else names) if c not in bucket)
    return picked


def _dump(repo: Path, out: Path, spec: str) -> None:
    """子プロセス側: `repo` の木で各ケースを流し、`{関数: {ケース: 出力}}` を `out` に書く。"""
    _prepare(repo)
    import _function_golden as fg
    picked = json.loads(spec)
    fg.import_check(repo, list(picked))
    result = {func: fg.payload(func, cases) for func, cases in picked.items()}
    out.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


def _run_side(repo: Path, picked: dict, out: Path) -> dict:
    env = dict(os.environ, PYTHONPATH=str(repo))
    subprocess.run([sys.executable, str(Path(__file__).resolve()), "--_dump", str(repo), str(out),
                    json.dumps(picked, ensure_ascii=False)], cwd=repo, env=env, check=True)
    return json.loads(out.read_text(encoding="utf-8"))


def _diff(ref: str, picked: dict, max_rows: int) -> int:
    import _function_golden as fg
    tmp = Path(tempfile.mkdtemp(prefix="function-golden-diff-"))
    wt = tmp / "wt-old"
    try:
        subprocess.run(["git", "-C", str(ROOT), "worktree", "add", "--detach", "-q", str(wt), ref], check=True)
        old = _run_side(wt, picked, tmp / "old.json")
        new = _run_side(ROOT, picked, tmp / "new.json")
    except subprocess.CalledProcessError as e:
        print(f"実行できません: {e}", file=sys.stderr)
        return 2
    finally:
        subprocess.run(["git", "-C", str(ROOT), "worktree", "remove", "--force", str(wt)], check=False,
                       stderr=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(ROOT), "worktree", "prune"], check=False)
        shutil.rmtree(tmp, ignore_errors=True)
    total = differing = 0
    for func, cases in picked.items():
        for case in cases:
            total += 1
            o, n = old[func][case], new[func][case]
            if fg.canonical(o) == fg.canonical(n):
                print(f"== {func}/{case}: 同じ")
                continue
            differing += 1
            print(f"-- {func}/{case}: 違う")
            rows = fg.diff_lines(o, n, f"{func}/{case}")
            for line in rows[:max_rows]:
                print("   " + line)
            if len(rows) > max_rows:
                print(f"   …（差分 残り {len(rows) - max_rows} 行）")
    print(f"\n比べたケース: {total} / 違いあり: {differing}")
    if not differing:
        print("差はありません")
    return 1 if differing else 0


def _write(picked: dict) -> int:
    import _function_golden as fg
    for func, cases in picked.items():
        data = fg.read_golden(func) if fg.golden_path(func).exists() else {}
        fresh = fg.payload(func, cases)
        merged = {case: fresh.get(case, data.get(case)) for case in fg.case_names(func)
                  if case in fresh or case in data}
        fg.write_golden(func, merged)
        print(f"{func}: {len(fresh)} ケースを書いた（全 {len(merged)}）")
    for stale in sorted(p for p in fg.GOLDEN_DIR.glob("*.json") if p.stem not in fg.FUNCTIONS):
        stale.unlink()
        print(f"{stale.stem}: 関数が無いので期待値を消した")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--diff", metavar="GIT_REF")
    ap.add_argument("--case", action="append")
    ap.add_argument("--max-rows", type=int, default=40)
    ap.add_argument("--_dump", nargs=3, help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a._dump:
        _dump(Path(a._dump[0]), Path(a._dump[1]), a._dump[2])
        return 0
    _prepare(ROOT)
    import _function_golden as fg
    picked = _selected(fg, a.case)
    if picked is None:
        ap.error(f"知らない関数かケース: {a.case}")
    if a.write:
        return _write(picked)
    if a.diff:
        return _diff(a.diff, picked, a.max_rows)
    ap.error("--write・--diff のどちらかを指定してください")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
