#!/usr/bin/env python3
"""合流のゲート（`make gate-merge`）。複数の作業の枝をまとめて合流した後に 1 回流し、前に成功した合流のゲートの後の変更を全部確かめる。

どこまで確かめたかは、成功したコミットを指す ref（`refs/gate-merge/<枝>`・push されない）で覚える。失敗・中断・途中でコミットが
動いた回は進めないので、次の回が同じ変更をもう一度対象にする。覚えが無ければ全部を流す。正典は `docs/20-開発ハーネス.md` §5。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci import gate_run, gate_slice  # noqa: E402 (木の根を sys.path に載せた後で import する)
from scripts.ci.gate_refs import RefIndex  # noqa: E402

_REFS = "refs/gate-merge/"
_BUDGET_SEC = int(os.environ.get("SHERPA_UNIT_BUDGET_SEC", "300"))
_SUITES = ("api", "integration", "e2e")


@dataclass
class Plan:
    """流すもの。"""
    base: str                   # 対象の始まり（覚えのあるコミット）。空なら全部
    reason: str
    records: bool               # 成功したら、ここまで確かめたと覚えてよいか
    commands: list[list[str]]


def _ancestor(root: Path, old: str, new: str) -> bool:
    return not subprocess.run(["git", "merge-base", "--is-ancestor", old, new], cwd=root, capture_output=True).returncode


def verified_commit(root: Path) -> str:
    """今のコミットの祖先のうち、合流のゲートが成功したいちばん近いコミット。無ければ空。"""
    marked = gate_run.git(root, "for-each-ref", "--format=%(objectname)", _REFS).split()
    near = [c for c in marked if _ancestor(root, c, "HEAD")]
    return min(near, key=lambda c: int(gate_run.git(root, "rev-list", "--count", f"{c}..HEAD")), default="")


def _remember(root: Path, commit: str) -> str:
    branch = gate_run.git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    ref = _REFS + (branch if branch != "HEAD" else "detached")
    subprocess.run(["git", "update-ref", ref, commit], cwd=root, check=True)
    return ref


def make_plan(root: Path, asked: str, full: bool = False) -> Plan:
    """始まりを決め、単体・契約の全件（slow 以外）＋関係する slow＋変更の領域のスイートの全件を並べる。
    `asked`（手で指定した始まり）の回は、前の検収との間の変更を見ていないことがあるので、成功しても検収済みと覚えない。"""
    if asked and not gate_run.is_commit(root, asked):
        raise SystemExit(f"NG: コミット {asked} が見つかりません")
    base = gate_run.git(root, "merge-base", asked, "HEAD").strip() if asked else verified_commit(root)
    records = not asked
    reason = (f"指定された {asked} の後の変更（成功しても検収済みとは覚えない）" if asked else
              f"今のコミット {base[:9]} の試験は、前の回で全部通っている（流し直さなくてよい。時間の予算の超過は、その回の結果で見る）" if base == gate_run.git(root, "rev-parse", "HEAD").strip() else
              f"前に成功した合流のゲート {base[:9]} の後の変更" if base else "成功した合流のゲートの記録が無いので、全部を流す")

    pytest = [sys.executable, "-m", "pytest"]
    commands = [[*pytest, "tests/unit", "tests/contract", "-m", "not slow", "-q"]]
    all_slow = [*pytest, "tests/unit", "tests/contract", "-m", "slow", "-q"]
    if base:
        result, _files = gate_slice.select_for(root, base, RefIndex(root))
        if result.retirement_violation:
            raise SystemExit(f"NG: {result.retirement_reason}")
    if not base or full:
        if full:
            reason, records = "全件を計測（検収済みとは覚えない）", False
        return Plan(base, reason, records, [*commands, all_slow, *([*pytest, f"tests/{s}", "-q"] for s in _SUITES)])
    slow = gate_slice.slow_files(root, result.related)
    if result.escalated and not result.not_slow_dirs:
        commands.append(all_slow)
    elif slow:
        commands.append([*pytest, *slow, "-m", "slow", "-q"])
    commands += [[*pytest, f"tests/{s}", "-q"] for s in _SUITES if s in result.areas]
    return Plan(base, reason, records, commands)


def _blockers(root: Path, plan: Plan) -> list[str]:
    """流しても確かめたことにならない理由。"""
    stop = [] if not gate_run.git(root, "status", "--porcelain").strip() else ["未コミットか未追跡の変更があります（どのコミットを確かめたか残せません）"]
    stop += [] if shutil.which("ruff") else ["ruff が PATH にありません"]
    suites = {c[3].partition("/")[2] for c in plan.commands}
    return stop + [f"{name} に届きません（試験が飛ばされ、確かめたことになりません）" for name in gate_run.missing_services(suites)]


def _static_checks(root: Path, base: str) -> bool:
    commands = ([sys.executable, "scripts/ci/check_sizes.py", "--base", base], ["ruff", "check", "."])
    return all([subprocess.run(c, cwd=root).returncode == 0 for c in commands])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="", help="対象の始まり（既定: 前に成功した合流のゲートのコミット）")
    parser.add_argument("--dry-run", action="store_true", help="流すものだけ表示する")
    parser.add_argument("--measure", choices=("serial", "split"), help="検収記録を進めず全件を計測する")
    args = parser.parse_args(argv)
    root = Path(gate_run.git(Path.cwd(), "rev-parse", "--show-toplevel").strip())

    # ① 確かめるコミットを固定し、何を流すかを決める
    head = gate_run.git(root, "rev-parse", "HEAD").strip()
    plan = make_plan(root, args.base, bool(args.measure))
    print(f"合流のゲート: {plan.reason}")
    for command in plan.commands:
        print("  " + " ".join(command[3:])[:200])
    stop = _blockers(root, plan)
    for reason in stop:
        print(f"NG: {reason}")
    if args.dry_run or stop:
        return 4 if stop else 0

    # ② 静的な検査と試験。落ちても最後まで流し、結果をまとめて見せる
    try:
        held = gate_run.hold_worktree(root)
    except gate_run.AlreadyRunning as e:
        print(f"NG: この作業場所でゲートがもう流れています: {e}")
        return 4
    with held:
        sys.stdout.flush()
        clean = _static_checks(root, plan.base)
        record = gate_run.new_record(root, plan.base or head, set())
        if args.measure == "split":
            record = gate_run.run(root, plan.commands, record, split=True)
        else:
            record = gate_run.run(root, plan.commands, record)
    # 印 slow だけは、この OS で動かない試験しか選ばれないことがあるので、全部飛ばした回を許す（0 件は許さない）。
    idle = [p.name for p in record.parts if not p.tests or (p.tests == p.skipped and not p.name.endswith("（slow）"))]
    lost = [f"{p.name} {p.outages} 件" for p in record.parts if p.outages]
    for part in record.parts:
        print(f"  {part.name}: 終了コード {part.returncode}・{part.tests} 件（スキップ {part.skipped}）・{part.seconds:.0f} 秒")

    # ③ 全部通り、コミットが動いていないときだけ、ここまで確かめたと覚える
    passed = clean and record.returncode == 0 and not idle and not lost
    moved = gate_run.git(root, "rev-parse", "HEAD").strip() != head or bool(gate_run.git(root, "status", "--porcelain").strip())
    if idle:
        print(f"NG: 1 件も動いていないスイートがあります: {', '.join(idle)}")
    if lost:
        print(f"NG: サービスの停止で飛ばされた試験があります: {', '.join(lost)}")
    if moved:
        print("NG: 流している間にコミットか作業ツリーが変わりました")
    if not passed or moved:
        print("検収済みにしません。次の回も同じ変更を対象にします" + (f"（落ちたファイル: {', '.join(record.failed_files)}）" if record.failed_files else ""))
        return record.returncode or 1
    print(f"検収済み: {head[:9]}（{_remember(root, head)}）" if plan.records else "試験は通りました（検収済みとは覚えません）")
    if record.parts[0].seconds > _BUDGET_SEC:
        print(f"NG: 単体+契約の壁時計が予算 {_BUDGET_SEC} 秒を超えました（{record.parts[0].seconds:.0f} 秒）。試験の結果には影響しません")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
