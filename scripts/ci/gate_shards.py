"""単体と契約の試験だけを CI と同じ組に分け、全組の結果を照合する。"""
from __future__ import annotations

import json
import subprocess
import time
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from scripts.ci.ci_partition import PARTS, SLOW_PARTS


def _one(root: Path, cmd: list[str], env: dict[str, str], dest: Path, label: str) -> int:
    report = dest / f"{label}.xml"
    manifest = dest / f"{label}.json"
    args = [*cmd, "-p", "scripts.ci.ci_partition", "--ci-part", label, "--ci-manifest", str(manifest),
            f"--junitxml={report}"]
    start = time.monotonic()
    code = subprocess.run(args, cwd=root, env=env).returncode
    print(f"単体・契約 {label} 終了コード {code}・{time.monotonic() - start:.1f} 秒", flush=True)
    return code


def _combine(dest: Path, labels: list[str], report: Path) -> None:
    expected = None
    actual = Counter()
    merged = ET.Element("testsuites")
    for label in labels:
        data = json.loads((dest / f"{label}.json").read_text(encoding="utf-8"))
        collected = Counter(data["all"])
        if expected is None:
            expected = collected
        if collected != expected or not data["selected"]:
            raise ValueError(f"{label} の試験一覧が一致しないか、対象が空です")
        tree = ET.parse(dest / f"{label}.xml")
        cases = list(tree.iter("testcase"))
        if len(cases) != len(data["selected"]):
            raise ValueError(f"{label} の実行件数が選択件数と異なります")
        actual.update(data["selected"])
        merged.extend(tree.getroot().findall("testsuite"))
    if actual != expected or any(n != 1 for n in actual.values()):
        raise ValueError("分割後の試験に漏れか重複があります")
    ET.ElementTree(merged).write(report, encoding="utf-8")


def run(root: Path, cmd: list[str], env: dict[str, str], report: Path) -> int:
    """使い捨て DB が有効な環境で通常組または slow 組を並行実行する。"""
    if env.get("SHERPA_TEST_PG_DSN") or env.get("SHERPA_TEST_DB_SHARED") == "1":
        raise ValueError("共有 DB の指定があるため分割できません")
    labels = ([f"slow-{i}" for i in range(SLOW_PARTS)] if "slow" in cmd
              else [str(i) for i in range(PARTS)])
    dest = report.with_suffix(".parts")
    dest.mkdir()
    with ThreadPoolExecutor(max_workers=len(labels)) as pool:
        futures = [pool.submit(_one, root, cmd, env, dest, label) for label in labels]
        codes = [f.result() for f in futures]
    try:
        _combine(dest, labels, report)
    except (KeyError, TypeError, ValueError, ET.ParseError, OSError) as exc:
        print(f"NG: 分割結果を照合できません（{exc}）")
        return 2
    return next((code if code != 5 else 2 for code in codes if code), 0)
