#!/usr/bin/env python3
"""`make doctor` の「Codex のサンドボックス」と同じ確かめ（`codex sandbox` で 1 コマンドを流す）を、呼んだプロセスの中で行う。
台本が unit と同じ利用者・硬化の一時の unit（systemd-run）の中から呼ぶ。結果は「状態<TAB>説明」の 1 行。"""
from __future__ import annotations

import sys
from pathlib import Path

APP = Path("/opt/sherpa/Sherpa")
sys.path[:0] = [str(APP), str(APP / "scripts")]

from doctor_parts import codex_checks

r = codex_checks.check_codex_sandbox(True)
print(f"{r.status}\t{getattr(r, 'detail', '') or getattr(r, 'message', '')}")
sys.exit(0 if r.status == "ok" else 1)
