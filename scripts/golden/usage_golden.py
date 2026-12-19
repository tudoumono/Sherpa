#!/usr/bin/env python3
"""利用統計（部品 `sherpa.store.usage_agg`）の出力の期待値（ゴールデン）を作り直す／コミット間で比べる道具。

② 戻り値の全体（既定・Postgres を使う）: 使い捨ての DB を作って `tests/_usage_seed.py` で仕込み、入口ごとの戻り値を固定する。
① SQL の流れ（`--sql`・DB を使わない）: 偽の接続で、接続の開け閉めと SQL の文・引数・順番を固定する。

    scripts/golden/usage_golden.py --write                   # tests/api/goldens/usage/ を作り直す
    scripts/golden/usage_golden.py --diff <git-ref>          # <git-ref> の sherpa と今の作業ツリーの sherpa の戻り値を比べる
    scripts/golden/usage_golden.py --sql --write             # tests/unit/goldens/usage_sql/ を作り直す
    scripts/golden/usage_golden.py --sql --diff main --case usage_stats

  --case  ケース名（複数指定可・省略時は全部）。 --max-rows  違うケースごとに出す全文の差分の行数の上限。
  ② の --diff は、データを 1 回だけ仕込み、両方の木に同じ期間で入口を呼ばせて、生の戻り値（JSON にしたもの）を比べる。
  `SHERPA_TEST_PG_DSN` があればその DB を使い、無ければ使い捨ての DB を作って最後に消す。
  終了コード: --diff は差分 0 なら 0・あれば 1・実行できなければ 2。
試験: tests/api/test_usage_golden.py・tests/unit/test_usage_sql_golden.py
"""
from __future__ import annotations

import argparse
import contextlib
import difflib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "unit"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT))
import _usage_seed as us  # noqa: E402
import _usage_sql_golden as sg  # noqa: E402

_OLD_SLOT, _NEW_SLOT = 1, 0


def _db_name() -> str:
    """使い捨て DB の名前（試験の土台の残り掃除が拾う形 `sherpa_test_run_<base36 の時刻>_<pid>_<6 桁>`）。"""
    digits, n, ts36 = "0123456789abcdefghijklmnopqrstuvwxyz", int(time.time()), ""
    while n:
        n, r = divmod(n, 36)
        ts36 = digits[r] + ts36
    return f"sherpa_test_run_{ts36}_{os.getpid()}_{random.SystemRandom().getrandbits(24):06x}"


@contextlib.contextmanager
def _isolated_db():
    """仕込み先の DB を用意して `SHERPA_PG_DSN` に入れる（子プロセスにも引き継ぐ）。"""
    import psycopg
    from psycopg import conninfo
    from sherpa import store
    from sherpa.store import db as store_db
    explicit = os.environ.get("SHERPA_TEST_PG_DSN")
    if explicit:
        os.environ["SHERPA_PG_DSN"] = explicit
        store.init_schema()
        yield
        return
    orig = store._dsn()
    name = _db_name()
    params = conninfo.conninfo_to_dict(orig)
    params["dbname"] = name
    with psycopg.connect(orig, autocommit=True, connect_timeout=5) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    os.environ["SHERPA_PG_DSN"] = conninfo.make_conninfo(**params)
    try:
        store.init_schema()
        yield
    finally:
        with contextlib.suppress(Exception):
            store_db.close_pg_pool(timeout=5.0)
        with psycopg.connect(orig, autocommit=True, connect_timeout=5) as c:
            c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


# ---- 子プロセス側 ----

def _load_sherpa(repo: Path) -> None:
    sys.path.insert(0, str(repo))
    import sherpa
    if Path(sherpa.__file__).resolve().parents[1] != repo.resolve():
        raise SystemExit(f"sherpa が {repo} から読まれていません: {sherpa.__file__}")


def _dump(repo: Path, out: Path, info: Path, slot: int, cases: list[str]) -> None:
    """`repo` の sherpa で各ケースの生の戻り値（`quality_record` だけは比べる形）を `{ケース}.json` に書く。"""
    _load_sherpa(repo)
    seeded = us.Seeded.from_json(info.read_text(encoding="utf-8"))
    out.mkdir(parents=True, exist_ok=True)
    for case in cases:
        try:
            value = (us.snapshot(case, seeded, slot) if case == "quality_record"
                     else json.loads(json.dumps(us.raw_case(case, seeded, slot), ensure_ascii=False, default=str)))
        except Exception as e:
            value = {"__error__": f"{type(e).__name__}: {e}"}
        (out / f"{case}.json").write_text(us.pretty(value), encoding="utf-8")


def _dump_sql(repo: Path, out: Path, cases: list[str]) -> None:
    _load_sherpa(repo)
    out.mkdir(parents=True, exist_ok=True)
    for case in cases:
        try:
            value = sg.case_flow(case)
        except Exception as e:
            value = {"__error__": f"{type(e).__name__}: {e}"}
        (out / f"{case}.json").write_text(sg.pretty(value), encoding="utf-8")


# ---- 比べる ----

def _run_side(repo: Path, args: list[str]) -> None:
    env = dict(os.environ, PYTHONPATH=str(repo))
    subprocess.run([sys.executable, str(Path(__file__).resolve()), *args], cwd=repo, env=env, check=True)


def _compare(cases: list[str], old_dir: Path, new_dir: Path, max_rows: int, rows_of) -> int:
    differing = errors = 0
    for case in cases:
        old_text = (old_dir / f"{case}.json").read_text(encoding="utf-8")
        new_text = (new_dir / f"{case}.json").read_text(encoding="utf-8")
        old, new = json.loads(old_text), json.loads(new_text)
        old_error, new_error = (v.get("__error__") if isinstance(v, dict) else None for v in (old, new))
        if old_error or new_error:
            errors += 1
            print(f"!! {case}: 実行エラー old={old_error} new={new_error}")
        elif us.same(old, new):
            print(f"== {case}: 同じ")
        else:
            differing += 1
            print(f"-- {case}: 違う")
            for row in rows_of(old, new, case):
                print("   " + row)
            diff = list(difflib.unified_diff(old_text.splitlines(True), new_text.splitlines(True),
                                             f"old/{case}.json", f"new/{case}.json", n=2))
            for line in diff[:max_rows]:
                print("   " + line.rstrip("\n"))
            if len(diff) > max_rows:
                print(f"   …（全文の差分 残り {len(diff) - max_rows} 行）")
    print(f"\n比べたケース: {len(cases)} / 違いあり: {differing} / 実行エラー: {errors}")
    if not differing and not errors:
        print("差はありません")
    return 2 if errors else (1 if differing else 0)


def _diff(ref: str, cases: list[str], max_rows: int, sql: bool) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="usage-golden-diff-"))
    wt = tmp / "wt-old"
    try:
        subprocess.run(["git", "-C", str(ROOT), "worktree", "add", "--detach", "-q", str(wt), ref], check=True)
        if sql:
            _run_side(wt, ["--_dump-sql", str(wt), str(tmp / "old"), *cases])
            _run_side(ROOT, ["--_dump-sql", str(ROOT), str(tmp / "new"), *cases])
            return _compare(cases, tmp / "old", tmp / "new", max_rows, sg.diff_rows)
        with _isolated_db():
            seeded = us.seed()
            info = tmp / "seeded.json"
            info.write_text(seeded.to_json(), encoding="utf-8")
            try:
                _run_side(wt, ["--_dump", str(wt), str(tmp / "old"), str(info), str(_OLD_SLOT), *cases])
                _run_side(ROOT, ["--_dump", str(ROOT), str(tmp / "new"), str(info), str(_NEW_SLOT), *cases])
            finally:
                us.cleanup(seeded)
        return _compare(cases, tmp / "old", tmp / "new", max_rows, lambda o, n, c: us.diff_rows(o, n, c))
    except subprocess.CalledProcessError as e:
        print(f"実行できません: {e}", file=sys.stderr)
        return 2
    finally:
        subprocess.run(["git", "-C", str(ROOT), "worktree", "remove", "--force", str(wt)], check=False,
                       stderr=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(ROOT), "worktree", "prune"], check=False)
        shutil.rmtree(tmp, ignore_errors=True)


def _write(cases: list[str], sql: bool) -> int:
    if sql:
        for case in cases:
            flow = sg.case_flow(case)
            sg.write_golden(case, flow)
            print(f"{case}: connections={flow['connections']} events={len(flow['events'])}")
        return 0
    with _isolated_db():
        seeded = us.seed()
        print(f"仕込んだ週: {seeded.base.date()}")
        try:
            for case in cases:
                data = us.snapshot(case, seeded)
                us.write_golden(case, data)
                print(f"{case}: {len(us.pretty(data))} 字")
        finally:
            us.cleanup(seeded)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--diff", metavar="GIT_REF")
    ap.add_argument("--sql", action="store_true")
    ap.add_argument("--case", action="append")
    ap.add_argument("--max-rows", type=int, default=20)
    ap.add_argument("--_dump", nargs="+", help=argparse.SUPPRESS)
    ap.add_argument("--_dump-sql", nargs="+", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a._dump:
        _dump(Path(a._dump[0]), Path(a._dump[1]), Path(a._dump[2]), int(a._dump[3]), a._dump[4:])
        return 0
    if a._dump_sql:
        _dump_sql(Path(a._dump_sql[0]), Path(a._dump_sql[1]), a._dump_sql[2:])
        return 0
    known = list(sg.CASES) if a.sql else list(us.CASES)
    cases = a.case or known
    unknown = [case for case in cases if case not in known]
    if unknown:
        ap.error(f"知らないケース: {unknown}")
    if a.write:
        return _write(cases, a.sql)
    if a.diff:
        return _diff(a.diff, cases, a.max_rows, a.sql)
    ap.error("--write・--diff のどちらかを指定してください")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
