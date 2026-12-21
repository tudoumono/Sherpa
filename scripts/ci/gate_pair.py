"""同じ最終候補を独立した二つの Compose 環境で検証し、試験の範囲と時間を比較する。"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from scripts.ci import gate_run

_PORTS = {"postgres": (5432,), "neo4j": (7474, 7687), "elasticsearch": (9200,)}


@dataclass
class Target:
    root: Path
    project: str
    python: Path
    ports: dict[int, int]

    def environment(self, log_dir: Path) -> dict[str, str]:
        env = dict(os.environ)
        for key in ("SHERPA_PG_DSN", "DATABASE_URL", "SHERPA_TEST_PG_DSN", "SHERPA_TEST_DB_SHARED",
                    "PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "SHERPA_USE_FIXTURES", "PYTEST_ADDOPTS",
                    "MAKEFLAGS", "MFLAGS", "GNUMAKEFLAGS", "MAKELEVEL"):
            env.pop(key, None)
        return dict(env, PY=str(self.python), PYTHON_BIN=str(self.python), COMPOSE_PROJECT_NAME=self.project,
                    PGHOST="127.0.0.1", PGPORT=str(self.ports[5432]),
                    SHERPA_NEO4J_HTTP_PORT=str(self.ports[7474]), SHERPA_NEO4J_BOLT_PORT=str(self.ports[7687]),
                    SHERPA_ES_PORT=str(self.ports[9200]), ES_URL=f"http://127.0.0.1:{self.ports[9200]}",
                    NEO4J_URI=f"bolt://127.0.0.1:{self.ports[7687]}", PYTEST_PLUGINS="scripts.ci.gate_inventory",
                    GATE_INVENTORY=str(log_dir))


def bindings(rows: list[dict], project: str) -> dict[int, int]:
    ports = {}
    for row in rows:
        name = row["Service"]
        if name not in _PORTS:
            continue
        if row["Project"] != project or row["Health"] != "healthy":
            raise ValueError(f"{project} の {name} が準備できていません")
        for item in row["Publishers"] or []:
            port = item["TargetPort"]
            if port not in _PORTS[name]:
                continue
            published = item["PublishedPort"]
            if item["URL"] != "127.0.0.1" or not published or port in ports or published in (5432, 7474, 7687, 9200):
                raise ValueError("専用のローカルポートが必要です")
            ports[port] = published
    if set(ports) != {p for values in _PORTS.values() for p in values}:
        raise ValueError("試験用のサービスが足りません")
    return ports


def target(root: Path, project: str, python: Path) -> Target:
    if project == "sherpa-mvp" or not project or not python.is_absolute() or not python.is_file():
        raise ValueError("専用の Compose プロジェクトと Python の絶対パスが必要です")
    output = subprocess.check_output(["docker", "compose", "-p", project, "ps", "--format", "json"], cwd=root, text=True)
    rows = [json.loads(line) for line in output.splitlines()]
    for row in rows:
        if row["Service"] in _PORTS:
            label = '{{index .Config.Labels "com.docker.compose.project.working_dir"}}'
            directory = subprocess.check_output(["docker", "inspect", "--format", label, row["ID"]], text=True).strip()
            if not directory or Path(directory).resolve() != root:
                raise ValueError(f"{project} は指定の作業場所で起動していません")
    return Target(root, project, python, bindings(rows, project))


def revision(merge: Target, release: Target) -> str:
    if merge.root == release.root or merge.project == release.project or set(merge.ports.values()) & set(release.ports.values()):
        raise ValueError("作業場所・サービス・ポートを分けてください")
    heads = set()
    for t in (merge, release):
        if gate_run.git(t.root, "status", "--porcelain").strip() or (t.root / ".env").exists():
            raise ValueError(f"{t.root} に変更または .env があります")
        heads.add(gate_run.git(t.root, "rev-parse", "HEAD").strip())
    if len(heads) != 1:
        raise ValueError("コミットが一致しません")
    return heads.pop()


def inventory(folder: Path, expected: int) -> dict[str, str]:
    files = list(folder.glob("*.json"))
    if len(files) != expected:
        raise ValueError(f"{folder.name} の試験記録が {len(files)} / {expected} 件です")
    results = {}
    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        ids = data["collected"]
        if data["status"] or not ids or Counter(ids) != Counter(k for k, _ in data["results"]):
            raise ValueError(f"{path.name} の試験が失敗、中断、または欠落しています")
        if not any(outcome == "passed" for _, outcome in data["results"]):
            raise ValueError(f"{path.name} の全件がスキップされました")
        for key, outcome in data["results"]:
            if key in results or not (outcome == "passed" or outcome.startswith("skipped:")):
                raise ValueError(f"重複または実行異常 {key}")
            results[key] = outcome
    return results


def run(t: Target, folder: Path, command: list[str]) -> int:
    folder.mkdir()
    start = time.monotonic()
    print(f"{folder.name} 開始 {folder / 'run.log'}", flush=True)
    with (folder / "run.log").open("w", encoding="utf-8") as log:
        code = subprocess.run(command, cwd=t.root, env=t.environment(folder), stdout=log, stderr=subprocess.STDOUT).returncode
    print(f"{folder.name} 終了コード {code}・{time.monotonic() - start:.1f} 秒", flush=True)
    return code


def check_registry(t: Target, directory: Path) -> None:
    """使い捨て DB の外にある登録台帳を照会できることを開始前に確認する。"""
    code = """
import psycopg
from sherpa.store._db_connections import _dsn
with psycopg.connect(_dsn(), connect_timeout=5) as db:
    db.execute("SELECT world_id FROM worlds LIMIT 0")
"""
    result = subprocess.run([str(t.python), "-c", code], cwd=t.root, env=t.environment(directory),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode:
        raise ValueError(f"{t.project} の登録台帳を照会できません。専用 DB の初期設定を確認してください")


def measure(merge: Target, release: Target, serial: bool) -> int:
    head = revision(merge, release)
    directory = merge.root / "tmp/gate"
    directory.mkdir(parents=True, exist_ok=True)
    for t in (merge, release):
        check_registry(t, directory)
    dest = Path(tempfile.mkdtemp(prefix="pair-", dir=directory))
    mode = "serial" if serial else "split"
    print(f"対象 {head}・{mode}", flush=True)
    start = time.monotonic()
    with gate_run.hold_worktree(release.root), ThreadPoolExecutor(max_workers=1 if serial else 2) as pool:
        a = pool.submit(run, merge, dest / "merge", [str(merge.python), "scripts/ci/gate_merge.py", "--measure", mode])
        b = pool.submit(run, release, dest / "release", ["make", "gate-release"])
        codes = a.result(), b.result()
    elapsed = round(time.monotonic() - start, 1)
    print(f"経過 {elapsed} 秒")
    summary = {"commit": head, "mode": mode, "seconds": elapsed, "merge": codes[0], "release": codes[1]}
    (dest / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    if revision(merge, release) != head:
        raise ValueError("試験中にコミットが変わりました")
    first = inventory(dest / "merge", 5 if serial else 8)
    second = inventory(dest / "release", 5)
    if first != second:
        raise ValueError(f"試験 ID または結果が異なります（差 {len(set(first.items()) ^ set(second.items()))} 件）")
    skipped = sum(state.startswith("skipped:") for state in first.values())
    print(f"両環境の試験 ID・結果・スキップ理由が一致 {len(first)} 件（スキップ {skipped} 件）")
    return int(any(codes))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--merge-project", required=True)
    parser.add_argument("--release-project", required=True)
    parser.add_argument("--release-root", type=Path, required=True)
    parser.add_argument("--release-python", type=Path, required=True)
    parser.add_argument("--serial", action="store_true")
    args = parser.parse_args()
    try:
        merge = target(Path.cwd().resolve(), args.merge_project, Path(sys.executable))
        release = target(args.release_root.resolve(), args.release_project, args.release_python)
        return measure(merge, release, args.serial)
    except (gate_run.AlreadyRunning, OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"NG: {exc}")
        return 4


if __name__ == "__main__":
    sys.exit(main())
