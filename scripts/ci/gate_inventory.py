"""全件の比較用に pytest の試験 ID と結果を記録する。"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import uuid

from scripts.ci.gate_run import _RE_OUTAGE

_results: list[tuple[str, str]] = []


def pytest_configure(config):
    # 入れ子の pytest は別の試験なので集計に含めない。
    os.environ.pop("PYTEST_PLUGINS", None)


def pytest_runtest_logreport(report):
    if report.when == "call" or report.failed or report.skipped:
        state = report.outcome
        if report.skipped:
            reason = report.longrepr[-1] if isinstance(report.longrepr, tuple) else str(report.longrepr)
            if _RE_OUTAGE.search(reason):
                state = "outage"
            else:
                state = "skipped:" + hashlib.sha256(reason.encode()).hexdigest()
        _results.append((report.nodeid, state))


def pytest_sessionfinish(session, exitstatus):
    directory = Path(os.environ["GATE_INVENTORY"])
    data = {"collected": [item.nodeid for item in session.items], "results": _results, "status": int(exitstatus)}
    (directory / f"{uuid.uuid4().hex}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
