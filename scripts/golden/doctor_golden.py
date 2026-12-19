#!/usr/bin/env python3
"""環境の診断（部品 `scripts.doctor_parts`）の出力の期待値（ゴールデン）を作り直す／コミット間で比べる道具。

ケースは `tests/unit/_doctor_golden_cases.py`（`run_all` を流すもの）と `_doctor_golden_fn_cases.py`（検査の関数 1 つ）の名前:

    scripts/golden/doctor_golden.py --write                 # tests/unit/goldens/doctor/ の期待値を作り直す
    scripts/golden/doctor_golden.py --diff <git-ref>        # <git-ref> の木と今の作業ツリーの出力を比べる
    scripts/golden/doctor_golden.py --diff main --case openai_probe_ok --max-rows 40

  --case  ケース名（複数指定可・省略時は全部）。 --max-rows  違うケースごとに出す差分の行数の上限。
  終了コード: --diff は差分 0 なら 0・あれば 1・実行できなければ 2。
試験: tests/unit/test_doctor_golden.py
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
_LINE_CHARS = 300


def _prepare(repo: Path) -> None:
    """`repo` の sherpa・scripts を先に読む形に sys.path を組み、試験と同じく AI 系の環境変数を外す。"""
    sys.path[:0] = [str(repo), str(ROOT / "tests" / "unit"), str(ROOT / "tests")]
    from _ai_env_isolation import strip_ai_env_from_os_environ
    strip_ai_env_from_os_environ()


def _all_cases() -> list[str]:
    import _doctor_golden as dg
    return dg.run_all_cases() + dg.function_cases()


def _dump(repo: Path, out: Path, cases: list[str]) -> None:
    """子プロセス側: `repo` の木で各ケースを流し、`{ケース: 出力}` を `out` に書く。"""
    _prepare(repo)
    import _doctor_golden as dg
    dg.import_check(repo)
    result: dict[str, dict] = {}
    for case in cases:
        try:
            result[case] = dg.case_payload(case)
        except Exception as e:
            result[case] = {"error": f"{type(e).__name__}: {e}"}
    out.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


def _run_side(repo: Path, cases: list[str], out: Path) -> dict:
    env = dict(os.environ, PYTHONPATH=str(repo))
    subprocess.run([sys.executable, str(Path(__file__).resolve()), "--_dump", str(repo), str(out), *cases],
                   cwd=repo, env=env, check=True)
    return json.loads(out.read_text(encoding="utf-8"))


def _diff(ref: str, cases: list[str], max_rows: int) -> int:
    import _doctor_golden as dg
    tmp = Path(tempfile.mkdtemp(prefix="doctor-golden-diff-"))
    wt = tmp / "wt-old"
    try:
        subprocess.run(["git", "-C", str(ROOT), "worktree", "add", "--detach", "-q", str(wt), ref], check=True)
        old = _run_side(wt, cases, tmp / "old.json")
        new = _run_side(ROOT, cases, tmp / "new.json")
    except subprocess.CalledProcessError as e:
        print(f"実行できません: {e}", file=sys.stderr)
        shutil.rmtree(tmp, ignore_errors=True)
        return 2
    finally:
        subprocess.run(["git", "-C", str(ROOT), "worktree", "remove", "--force", str(wt)], check=False,
                       stderr=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(ROOT), "worktree", "prune"], check=False)
    shutil.rmtree(tmp, ignore_errors=True)
    differing = errors = 0
    for case in cases:
        o, n = old.get(case), new.get(case)
        if not o or not n or "error" in o or "error" in n:
            errors += 1
            print(f"!! {case}: 実行エラー old={(o or {}).get('error')} new={(n or {}).get('error')}")
        elif o == n:
            print(f"== {case}: 同じ")
        else:
            differing += 1
            print(f"-- {case}: 違う")
            rows = dg.diff_lines(o, n, case)
            for line in rows[:max_rows]:
                print("   " + (line if len(line) <= _LINE_CHARS else line[:_LINE_CHARS] + f"…（{len(line)} 字）"))
            if len(rows) > max_rows:
                print(f"   …（差分 残り {len(rows) - max_rows} 行）")
    print(f"\n比べたケース: {len(cases)} / 違いあり: {differing} / 実行エラー: {errors}")
    if not differing and not errors:
        print("差はありません")
    return 2 if errors else (1 if differing else 0)


def _write(cases: list[str]) -> int:
    import _doctor_golden as dg
    for path, names in ((dg.RUN_ALL_GOLDEN, dg.run_all_cases()), (dg.FUNCTIONS_GOLDEN, dg.function_cases())):
        selected = [case for case in cases if case in names]
        if not selected:
            continue
        data = dg.read_golden(path) if path.is_file() else {}
        for case in selected:
            data[case] = dg.case_payload(case)
            print(f"{case}: events={len(data[case]['events'])} logs={len(data[case]['logs'])}")
        dg.write_golden(path, {case: data[case] for case in names if case in data})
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
    _prepare(ROOT)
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
