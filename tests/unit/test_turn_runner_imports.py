"""回答の実行の側のモジュールが FastAPI を読まずに import できること（別のプロセスへ移すための前提）。"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
# 回答のワーカーの入口（`answer_worker.main`）が読み込むものまで含める。
_RUNNER_MODULES = ("sherpa.runtime_deps", "sherpa.turn_runner", "sherpa.chat_run", "sherpa.answer_worker",
                   "sherpa.log_setup", "sherpa.proxy_bypass", "sherpa.startup", "sherpa.store")


def test_runner_modules_import_without_fastapi():
    code = ("import importlib, sys\n"
            f"for m in {_RUNNER_MODULES!r}:\n"
            "    importlib.import_module(m)\n"
            "print(sorted(n for n in ('fastapi', 'starlette') if n in sys.modules))\n")
    out = subprocess.run([sys.executable, "-c", code], cwd=_ROOT, capture_output=True, text=True, timeout=120,
                         env={**os.environ, "PYTHONPATH": str(_ROOT)})
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().splitlines()[-1] == "[]"
