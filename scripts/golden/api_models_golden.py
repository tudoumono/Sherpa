#!/usr/bin/env python3
"""API の応答・入力の型（`sherpa.api_models` ほかの pydantic のモデル）の期待値（ゴールデン）を作り直す／コミット間で比べる道具。

ケースはモデルの名前（`tests/unit/_api_models_golden.py` の `cases`）:

    scripts/golden/api_models_golden.py --write                     # tests/unit/goldens/api_models/ の期待値を作り直す
    scripts/golden/api_models_golden.py --diff <git-ref>            # <git-ref> の木と今の作業ツリーの出力を比べる
    scripts/golden/api_models_golden.py --diff main --case AuthMeResponse --max-rows 40

  --case  モデルの名前（複数指定可・省略時は全部）。 --max-rows  違うモデルごとに出す差分の行数の上限。
  終了コード: --diff は差分 0 なら 0・あれば 1・実行できなければ 2。
試験: tests/unit/test_api_models_golden.py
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
    """`repo` の sherpa を先に読む形に sys.path を組む（補助は今の作業ツリーのものを使う）。"""
    sys.path[:0] = [str(repo), str(ROOT / "tests" / "unit")]


def _dump(repo: Path, out: Path, names: list[str]) -> None:
    """子プロセス側: `repo` の木で各モデルの出力を作り、`{名前: 出力}` を `out` に書く（`names` が空なら全部）。"""
    _prepare(repo)
    import _api_models_golden as ag
    ag.import_check(repo)
    result: dict[str, dict] = {}
    for name in names or ag.cases():
        try:
            result[name] = ag.case_payload(name)
        except Exception as e:
            result[name] = {"error": f"{type(e).__name__}: {e}"}
    out.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


def _run_side(repo: Path, names: list[str], out: Path) -> dict:
    env = dict(os.environ, PYTHONPATH=str(repo))
    subprocess.run([sys.executable, str(Path(__file__).resolve()), "--_dump", str(repo), str(out), *names],
                   cwd=repo, env=env, check=True)
    return json.loads(out.read_text(encoding="utf-8"))


def _diff(ref: str, names: list[str], max_rows: int) -> int:
    import _api_models_golden as ag
    tmp = Path(tempfile.mkdtemp(prefix="api-models-golden-diff-"))
    wt = tmp / "wt-old"
    try:
        subprocess.run(["git", "-C", str(ROOT), "worktree", "add", "--detach", "-q", str(wt), ref], check=True)
        old = _run_side(wt, names, tmp / "old.json")
        new = _run_side(ROOT, names, tmp / "new.json")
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
    for name in sorted(set(old) | set(new)):
        o, n = old.get(name), new.get(name)
        if not o or not n or "error" in o or "error" in n:
            errors += 1
            print(f"!! {name}: 片方に無いか実行エラー old={(o or {}).get('error', o is not None)} "
                  f"new={(n or {}).get('error', n is not None)}")
        elif o == n:
            print(f"== {name}: 同じ")
        else:
            differing += 1
            print(f"-- {name}: 違う")
            rows = ag.diff_lines(o, n, name)
            for line in rows[:max_rows]:
                print("   " + (line if len(line) <= _LINE_CHARS else line[:_LINE_CHARS] + f"…（{len(line)} 字）"))
            if len(rows) > max_rows:
                print(f"   …（差分 残り {len(rows) - max_rows} 行）")
    print(f"\n比べたモデル: {len(set(old) | set(new))} / 違いあり: {differing} / 実行エラー・片方だけ: {errors}")
    if not differing and not errors:
        print("差はありません")
    return 2 if errors else (1 if differing else 0)


def _write(names: list[str]) -> int:
    import _api_models_golden as ag
    known = ag.cases()
    payloads = {name: ag.case_payload(name) for name in names}
    for part in ag.PARTS:
        data = ag.read_golden(part) if ag.golden_path(part).is_file() else {}
        for name, payload in payloads.items():
            data[name] = payload[part]
        ag.write_golden(part, {name: data[name] for name in known if name in data})
    print(f"書いたモデル: {len(payloads)}（{ag.GOLDEN_DIR.relative_to(ROOT)}）")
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
    import _api_models_golden as ag
    known = ag.cases()
    unknown = [name for name in a.case or [] if name not in known]
    if unknown:
        ap.error(f"知らないモデル: {unknown}")
    if a.write:
        return _write(a.case or known)
    if a.diff:
        return _diff(a.diff, a.case or [], a.max_rows)
    ap.error("--write・--diff のどちらかを指定してください")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
