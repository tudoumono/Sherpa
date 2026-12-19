#!/usr/bin/env python3
"""文書の読み取り（部品 `sherpa.original_read`）の戻り値の期待値（ゴールデン）を作り直す／コミット間で比べる道具。

ケースは実物（`fixtures/` の原本・ROOT 相対のパス）と合成（`_doc_read_golden_synth.SYNTHETIC` の名前）:

    scripts/golden/doc_read_golden.py --write                 # tests/unit/goldens/doc_read/ の期待値を作り直す
    scripts/golden/doc_read_golden.py --diff <git-ref>        # <git-ref> の sherpa と今の作業ツリーの sherpa の出力を比べる
    scripts/golden/doc_read_golden.py --diff main --case xlsx_layout --max-rows 40

  --case  ケース名（複数指定可・省略時は全部）。 --max-rows  違うケースごとに出す全文の差分の行数の上限。
  終了コード: --diff は差分 0 なら 0・あれば 1・実行できなければ 2。
試験: tests/unit/test_doc_read_golden.py
"""
from __future__ import annotations

import argparse
import difflib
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
import _doc_read_golden as dg  # noqa: E402

_LINE_CHARS = 300


def _all_cases() -> list[str]:
    return dg.fixture_cases() + dg.synthetic_cases()


def _dump(repo: Path, out: Path, cases: list[str]) -> None:
    """子プロセス側: `repo` の sherpa で各ケースの全文を作り、`{番号}.json` と要約（`summary.json`）を書く。"""
    sys.path.insert(0, str(repo))
    import sherpa
    if Path(sherpa.__file__).resolve().parents[1] != repo.resolve():
        raise SystemExit(f"sherpa が {repo} から読まれていません: {sherpa.__file__}")
    out.mkdir(parents=True, exist_ok=True)
    summary: dict[str, dict] = {}
    for index, case in enumerate(cases):
        try:
            text = dg.case_text(case)
        except Exception as e:
            summary[case] = {"error": f"{type(e).__name__}: {e}"}
            continue
        (out / f"{index}.json").write_text(text, encoding="utf-8")
        summary[case] = dg.snapshot(text)
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")


def _run_side(repo: Path, cases: list[str], out: Path) -> dict:
    env = dict(os.environ, PYTHONPATH=str(repo))
    subprocess.run([sys.executable, str(Path(__file__).resolve()), "--_dump", str(repo), str(out), *cases],
                   cwd=repo, env=env, check=True)
    return json.loads((out / "summary.json").read_text(encoding="utf-8"))


def _report(index: int, case: str, old_dir: Path, new_dir: Path, max_rows: int) -> None:
    old = dg.pretty_lines((old_dir / f"{index}.json").read_text(encoding="utf-8"))
    new = dg.pretty_lines((new_dir / f"{index}.json").read_text(encoding="utf-8"))
    rows = list(difflib.unified_diff(old, new, f"old/{case}", f"new/{case}", n=2))
    for line in rows[:max_rows]:
        line = line.rstrip("\n")
        print("   " + (line if len(line) <= _LINE_CHARS else line[:_LINE_CHARS] + f"…（{len(line)} 字）"))
    if len(rows) > max_rows:
        print(f"   …（全文の差分 残り {len(rows) - max_rows} 行）")


def _diff(ref: str, cases: list[str], max_rows: int) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="doc-read-golden-diff-"))
    wt = tmp / "wt-old"
    try:
        subprocess.run(["git", "-C", str(ROOT), "worktree", "add", "--detach", "-q", str(wt), ref], check=True)
        old = _run_side(wt, cases, tmp / "old")
        new = _run_side(ROOT, cases, tmp / "new")
    except subprocess.CalledProcessError as e:
        print(f"実行できません: {e}", file=sys.stderr)
        shutil.rmtree(tmp, ignore_errors=True)
        return 2
    finally:
        subprocess.run(["git", "-C", str(ROOT), "worktree", "remove", "--force", str(wt)], check=False,
                       stderr=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(ROOT), "worktree", "prune"], check=False)
    differing = errors = 0
    for index, case in enumerate(cases):
        o, n = old.get(case, {}), new.get(case, {})
        if "error" in o or "error" in n or not o or not n:
            errors += 1
            print(f"!! {case}: 実行エラー old={o.get('error')} new={n.get('error')}")
        elif o == n:
            print(f"== {case}: 同じ")
        else:
            differing += 1
            print(f"-- {case}: 違う")
            for row in dg.diff_rows(o, n):
                print("   " + row)
            _report(index, case, tmp / "old", tmp / "new", max_rows)
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n比べたケース: {len(cases)} / 違いあり: {differing} / 実行エラー: {errors}")
    if not differing and not errors:
        print("差はありません")
    return 2 if errors else (1 if differing else 0)


def _write(cases: list[str]) -> int:
    for path, names in ((dg.FIXTURE_GOLDEN, set(dg.fixture_cases())), (dg.SYNTHETIC_GOLDEN, set(dg.synthetic_cases()))):
        selected = [case for case in cases if case in names]
        if not selected:
            continue
        data = dg.read_golden(path) if path.is_file() else {}
        data = {case: snap for case, snap in data.items() if case in names}
        for case in selected:
            data[case] = dg.snapshot(dg.case_text(case))
            print(f"{case}: calls={data[case]['calls']} errors={data[case]['errors']} "
                  f"clean_calls={data[case]['clean_calls']} ticks={data[case]['ticks']} sha256={data[case]['sha256'][:12]}")
        dg.write_golden(path, data)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--diff", metavar="GIT_REF")
    ap.add_argument("--case", action="append")
    ap.add_argument("--max-rows", type=int, default=20)
    ap.add_argument("--_dump", nargs="+", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a._dump:
        _dump(Path(a._dump[0]), Path(a._dump[1]), a._dump[2:])
        return 0
    known = _all_cases()
    cases = a.case or known
    unknown = [case for case in cases if case not in known]
    if unknown:
        ap.error(f"知らないケース: {unknown}")
    if a.write:
        return _write(cases)
    if a.diff:
        return _diff(a.diff, cases, a.max_rows)
    ap.error("--write・--diff のどちらかを指定してください")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
