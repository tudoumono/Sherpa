#!/usr/bin/env python3
"""取り込みの回（`ingest/runs/`）の取り込みの出力の期待値（ゴールデン）を作り直す／コミット間で比べる道具。

偽の Neo4j・偽の ES の上で、各ケースの戻り値・`ingest_runs`・台帳・外への呼び出しの順などを正規化して比べる（`tests/integration/_worker_golden.py`）:

    scripts/golden/worker_golden.py --write                       # tests/integration/goldens/worker/ の期待値を作り直す
    scripts/golden/worker_golden.py --diff <git-ref>              # <git-ref> の worker と今の作業ツリーの worker を、同じ補助・同じケースで比べる
    scripts/golden/worker_golden.py --diff main --case a_first_ingest --max-rows 20

  --case  ケース名（複数指定可・省略時は全部）。
  終了コード: --diff は差分 0 なら 0・あれば 1・実行できなければ 2。
  --diff は <git-ref> を一時の場所へ出し、今の作業ツリーの補助と試験のファイルをそこへ持ち込んで流す（基点にはこの試験が無いため）。
  Postgres は `tests/conftest.py` の使い捨て DB。pytest を子プロセスで起動して結果を JSON に書き出させる。
試験: tests/integration/test_worker_golden.py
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
sys.path.insert(0, str(ROOT / "tests" / "integration"))
sys.path.insert(0, str(ROOT / "tests" / "unit"))
sys.path.insert(0, str(ROOT))
GOLDEN_REL = "tests/integration/goldens/worker"
CARRIED = ("tests/integration/_worker_golden.py", "tests/integration/_worker_golden_cases.py",
           "tests/integration/test_worker_golden.py", "tests/unit/_es_golden.py")


def _case_names() -> list[str]:
    import _worker_golden_cases
    return list(_worker_golden_cases.CASES)


def _run_side(repo: Path, cases: list[str], tmp: Path, tag: str) -> dict:
    """`repo` の worker で各ケースを pytest の子プロセスから流し、正規化した結果を読み戻す。"""
    out = tmp / f"{tag}.json"
    env = dict(os.environ, PYTHONPATH=str(repo), WORKER_GOLDEN_DUMP=str(out), WORKER_GOLDEN_REPO=str(repo),
               WORKER_GOLDEN_CASES=",".join(cases), SHERPA_USE_FIXTURES="1")
    for k in ("SHERPA_TEST_PG_DSN", "SHERPA_TEST_DB_SHARED"):
        env.pop(k, None)
    cmd = [sys.executable, "-m", "pytest", "tests/integration/test_worker_golden.py::test_dump_for_tool",
           "-m", "integration", "-q", "-p", "no:cacheprovider"]
    subprocess.run(cmd, cwd=repo, env=env, check=True, stdout=subprocess.DEVNULL)
    return json.loads(out.read_text(encoding="utf-8"))


def _write(cases: list[str]) -> int:
    import _worker_golden as wg
    with tempfile.TemporaryDirectory(prefix="worker-golden-") as t:
        try:
            snaps = _run_side(ROOT, cases, Path(t), "new")
        except subprocess.CalledProcessError as e:
            print(f"実行できません: {e}", file=sys.stderr)
            return 2
    bad = [n for n in cases if "error" in snaps.get(n, {"error": "missing"})]
    for name in cases:
        if name in bad:
            print(f"!! {name}: {snaps.get(name, {}).get('error')}")
            continue
        wg.write_golden(name, snaps[name])
        print(f"{name}: sha256={wg.digest(snaps[name])[:12]} runs={len(snaps[name]['tables']['ingest_runs'])} calls={len(snaps[name]['calls'])}")
    return 2 if bad else 0


def _diff(ref: str, cases: list[str], max_rows: int) -> int:
    import _worker_golden as wg
    tmp = Path(tempfile.mkdtemp(prefix="worker-golden-diff-"))
    wt = tmp / "wt-old"
    try:
        subprocess.run(["git", "-C", str(ROOT), "worktree", "add", "--detach", "-q", str(wt), ref], check=True)
        for rel in CARRIED:
            shutil.copy2(ROOT / rel, wt / rel)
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
        elif wg.digest(o) == wg.digest(n):
            print(f"== {case}: 同じ")
        else:
            differing += 1
            print(f"-- {case}: 違う（sha256 {wg.digest(o)[:12]} -> {wg.digest(n)[:12]}）")
            for row in wg.diff_rows(o, n, max_rows):
                print("   " + row)
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n比べたケース: {len(cases)} / 違いあり: {differing} / 実行エラー: {errors}")
    if not differing and not errors:
        print("差はありません")
    return 2 if errors else (1 if differing else 0)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--diff", metavar="GIT_REF")
    ap.add_argument("--case", action="append")
    ap.add_argument("--max-rows", type=int, default=20)
    a = ap.parse_args()
    cases = a.case or _case_names()
    unknown = [c for c in cases if c not in _case_names()]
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
