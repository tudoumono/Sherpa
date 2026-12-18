#!/usr/bin/env python3
"""書き出しと同じ探し方（`_detect_chrome_path`）で Chromium を見つけ、起こせる（`--version` が返る）かを見る。
台本が unit と同じ利用者・硬化の一時の unit（systemd-run）の中から呼ぶ。結果は「状態<TAB>説明」の 1 行。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

APP = Path("/opt/sherpa/Sherpa")
sys.path.insert(0, str(APP))

from sherpa.providers.codex import sandbox

chrome = sandbox._detect_chrome_path()
if not chrome:
    print("ng\tChromium が見つからない")
    sys.exit(1)
r = subprocess.run([chrome, "--version"], capture_output=True, text=True, timeout=60, check=False)
out = (r.stdout or r.stderr or "").strip().splitlines()[:1] or ["出力なし"]
if r.returncode == 0:
    print(f"ok\t{chrome} を見つけて起こせた（{out[0][:80]}）")
    sys.exit(0)
print(f"ng\t{chrome}: 終了コード {r.returncode}・{out[0][:200]}")
sys.exit(1)
